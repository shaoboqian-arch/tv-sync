package com.tvsync.banner;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Bundle;
import android.util.Base64;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.TextView;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.EOFException;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * TVSync 电脑画面与声音接收端（无桌面图标）：
 * 监听本地 TCP 端口接收 TVSC v1 帧流，使用 MediaCodec 硬解 H.264、AudioTrack 播放 PCM 声音。
 */
public class ScreenActivity extends Activity implements SurfaceHolder.Callback {
    public static final int DEFAULT_PORT = 19890;

    private static final int FRAME_VIDEO = 1;
    private static final int FRAME_AUDIO = 2;
    private static final int FRAME_PING = 3;
    private static final int FRAME_RESET = 4;
    private static final int FRAME_STOP = 5;
    private static final int FLAG_HEVC = 4;

    private FrameLayout rootLayout;
    private SurfaceView surfaceView;
    private TextView hintView;

    private volatile Surface currentSurface;
    private volatile int port = DEFAULT_PORT;
    private volatile String statusLabel = "等待电脑推流连接…";

    private final AtomicBoolean running = new AtomicBoolean(false);
    private final Object socketLock = new Object();
    private ServerSocket serverSocket;
    private Socket clientSocket;

    private final ArrayBlockingQueue<VideoPacket> videoQueue = new ArrayBlockingQueue<>(12);
    private final ArrayBlockingQueue<byte[]> audioQueue = new ArrayBlockingQueue<>(8);
    private final Object videoQueueLock = new Object();
    private volatile boolean dropUntilKeyFrame = true;

    private Thread serverThread;
    private Thread videoThread;
    private Thread audioThread;

    private volatile int videoWidth = 1280;
    private volatile int videoHeight = 720;
    private volatile int audioRate = 48000;
    private volatile int audioChannels = 2;
    private volatile String videoMime = "video/avc";
    private volatile boolean codecResetRequested = false;

    private static final class VideoPacket {
        final byte[] data;
        final long ptsUs;
        final boolean keyFrame;

        VideoPacket(byte[] data, long ptsUs, boolean keyFrame) {
            this.data = data;
            this.ptsUs = ptsUs;
            this.keyFrame = keyFrame;
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(
                WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                        | WindowManager.LayoutParams.FLAG_FULLSCREEN);
        hideSystemUi();

        if (handleStopIntent(getIntent())) {
            finish();
            return;
        }
        parseIntentParams(getIntent());

        rootLayout = new FrameLayout(this);
        rootLayout.setBackgroundColor(Color.BLACK);

        surfaceView = new SurfaceView(this);
        FrameLayout.LayoutParams svParams = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
                Gravity.CENTER);
        rootLayout.addView(surfaceView, svParams);

        hintView = new TextView(this);
        hintView.setTextColor(Color.argb(220, 235, 240, 248));
        hintView.setBackgroundColor(Color.argb(150, 18, 20, 26));
        hintView.setTextSize(20f);
        hintView.setPadding(36, 20, 36, 20);
        hintView.setGravity(Gravity.CENTER);
        hintView.setText(statusLabel);
        FrameLayout.LayoutParams hvParams = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER);
        rootLayout.addView(hintView, hvParams);

        setContentView(rootLayout);
        surfaceView.getHolder().addCallback(this);

        startWorkerThreads();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (handleStopIntent(intent)) {
            stopEverything();
            finish();
            return;
        }
        int prevPort = port;
        parseIntentParams(intent);
        updateHint(statusLabel, true);
        if (port != prevPort) {
            stopEverything();
            startWorkerThreads();
        }
    }

    @Override
    protected void onDestroy() {
        stopEverything();
        super.onDestroy();
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_BACK || keyCode == KeyEvent.KEYCODE_ESCAPE) {
            stopEverything();
            finish();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        currentSurface = holder.getSurface();
        applyAspectLayout();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        currentSurface = holder.getSurface();
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        currentSurface = null;
    }

    private void hideSystemUi() {
        try {
            View decor = getWindow().getDecorView();
            decor.setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                            | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
        } catch (Throwable ignored) {
        }
    }

    private boolean handleStopIntent(Intent intent) {
        return intent != null && intent.getBooleanExtra("stop", false);
    }

    private void parseIntentParams(Intent intent) {
        if (intent == null) {
            return;
        }
        int p = intent.getIntExtra("port", DEFAULT_PORT);
        if (p > 0 && p <= 65535) {
            port = p;
        }
        String labelB64 = intent.getStringExtra("label");
        if (labelB64 != null && !labelB64.isEmpty()) {
            try {
                byte[] decoded = Base64.decode(labelB64, Base64.DEFAULT);
                String text = new String(decoded, StandardCharsets.UTF_8).trim();
                if (!text.isEmpty()) {
                    statusLabel = text;
                }
            } catch (Throwable ignored) {
            }
        }
    }

    private void updateHint(final String text, final boolean visible) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (hintView == null) {
                    return;
                }
                if (text != null) {
                    hintView.setText(text);
                }
                hintView.setVisibility(visible ? View.VISIBLE : View.GONE);
            }
        });
    }

    private void applyAspectLayout() {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (rootLayout == null || surfaceView == null) {
                    return;
                }
                int rw = rootLayout.getWidth();
                int rh = rootLayout.getHeight();
                if (rw <= 0 || rh <= 0 || videoWidth <= 0 || videoHeight <= 0) {
                    return;
                }
                double videoAspect = (double) videoWidth / (double) videoHeight;
                double rootAspect = (double) rw / (double) rh;
                int targetW = rw;
                int targetH = rh;
                if (rootAspect > videoAspect) {
                    targetW = Math.max(1, (int) Math.round(rh * videoAspect));
                } else {
                    targetH = Math.max(1, (int) Math.round(rw / videoAspect));
                }
                ViewGroup.LayoutParams lp = surfaceView.getLayoutParams();
                if (lp != null && (lp.width != targetW || lp.height != targetH)) {
                    lp.width = targetW;
                    lp.height = targetH;
                    surfaceView.setLayoutParams(lp);
                }
            }
        });
    }

    private void startWorkerThreads() {
        if (!running.compareAndSet(false, true)) {
            return;
        }
        videoQueue.clear();
        audioQueue.clear();

        serverThread = new Thread(new Runnable() {
            @Override
            public void run() {
                runServerLoop();
            }
        }, "tvsync-sc-srv");
        serverThread.start();

        videoThread = new Thread(new Runnable() {
            @Override
            public void run() {
                runVideoLoop();
            }
        }, "tvsync-sc-vid");
        videoThread.start();

        audioThread = new Thread(new Runnable() {
            @Override
            public void run() {
                runAudioLoop();
            }
        }, "tvsync-sc-aud");
        audioThread.start();
    }

    private void stopEverything() {
        running.set(false);
        synchronized (socketLock) {
            closeQuiet(clientSocket);
            clientSocket = null;
            closeQuiet(serverSocket);
            serverSocket = null;
        }
        videoQueue.clear();
        audioQueue.clear();
        if (serverThread != null) {
            serverThread.interrupt();
        }
        if (videoThread != null) {
            videoThread.interrupt();
        }
        if (audioThread != null) {
            audioThread.interrupt();
        }
    }

    private void runServerLoop() {
        try {
            ServerSocket ss = new ServerSocket();
            ss.setReuseAddress(true);
            ss.bind(new InetSocketAddress(port));
            synchronized (socketLock) {
                serverSocket = ss;
            }
            while (running.get()) {
                updateHint(statusLabel, true);
                Socket sock;
                try {
                    sock = ss.accept();
                } catch (IOException e) {
                    if (!running.get()) {
                        break;
                    }
                    continue;
                }
                synchronized (socketLock) {
                    clientSocket = sock;
                }
                try {
                    sock.setTcpNoDelay(true);
                    try {
                        sock.setReceiveBufferSize(512 * 1024);
                    } catch (Throwable ignored) {
                    }
                    handleClient(sock);
                } catch (Throwable ignored) {
                } finally {
                    synchronized (socketLock) {
                        closeQuiet(sock);
                        if (clientSocket == sock) {
                            clientSocket = null;
                        }
                    }
                    videoQueue.clear();
                    audioQueue.clear();
                }
            }
        } catch (Throwable t) {
            updateHint("接收端启动失败：" + t.getMessage(), true);
        }
    }

    private void handleClient(Socket sock) throws IOException {
        DataInputStream dis = new DataInputStream(new BufferedInputStream(sock.getInputStream(), 262144));
        byte[] hdr = new byte[16];
        dis.readFully(hdr);
        if (hdr[0] != 'T' || hdr[1] != 'V' || hdr[2] != 'S' || hdr[3] != 'C') {
            throw new IOException("Invalid magic");
        }
        int ver = hdr[4] & 0xFF;
        if (ver != 1) {
            throw new IOException("Unsupported version " + ver);
        }
        int flags = hdr[5] & 0xFF;
        boolean hevcStream = (flags & FLAG_HEVC) != 0;
        videoMime = hevcStream ? "video/hevc" : "video/avc";
        int w = ((hdr[6] & 0xFF) << 8) | (hdr[7] & 0xFF);
        int h = ((hdr[8] & 0xFF) << 8) | (hdr[9] & 0xFF);
        int rate = ((hdr[10] & 0xFF) << 24)
                | ((hdr[11] & 0xFF) << 16)
                | ((hdr[12] & 0xFF) << 8)
                | (hdr[13] & 0xFF);
        int ch = hdr[14] & 0xFF;
        if (w > 0 && h > 0) {
            videoWidth = w;
            videoHeight = h;
            applyAspectLayout();
        }
        if (rate > 0) {
            audioRate = rate;
        }
        if (ch == 1 || ch == 2) {
            audioChannels = ch;
        }
        synchronized (videoQueueLock) {
            videoQueue.clear();
            dropUntilKeyFrame = true;
        }
        codecResetRequested = true;
        updateHint("", false);

        while (running.get()) {
            int ftype;
            try {
                ftype = dis.readUnsignedByte();
            } catch (EOFException eof) {
                break;
            }
            long ptsUs = dis.readLong();
            int len = dis.readInt();
            if (len < 0 || len > 8 * 1024 * 1024) {
                break;
            }
            byte[] payload = len > 0 ? new byte[len] : new byte[0];
            if (len > 0) {
                dis.readFully(payload);
            }
            if (ftype == FRAME_VIDEO) {
                boolean key = containsKeyFrame(payload, hevcStream);
                enqueueVideo(new VideoPacket(payload, ptsUs, key));
            } else if (ftype == FRAME_AUDIO) {
                enqueueAudio(payload);
            } else if (ftype == FRAME_RESET) {
                synchronized (videoQueueLock) {
                    videoQueue.clear();
                    dropUntilKeyFrame = true;
                }
                codecResetRequested = true;
            } else if (ftype == FRAME_STOP) {
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        stopEverything();
                        finish();
                    }
                });
                break;
            } else if (ftype == FRAME_PING) {
                // 心跳包仅用于保活
            }
        }
    }

    private void enqueueVideo(VideoPacket pkt) {
        synchronized (videoQueueLock) {
            if (pkt.keyFrame) {
                if (dropUntilKeyFrame || videoQueue.remainingCapacity() == 0) {
                    videoQueue.clear();
                }
                dropUntilKeyFrame = false;
                videoQueue.offer(pkt);
                return;
            }
            if (dropUntilKeyFrame) {
                return;
            }
            if (!videoQueue.offer(pkt)) {
                // 队列满导致 P 帧必须丢弃时，同步丢弃后续参考链直到下一个关键帧到达，避免绿屏/色度撕裂
                dropUntilKeyFrame = true;
            }
        }
    }

    private void enqueueAudio(byte[] pcm) {
        while (audioQueue.remainingCapacity() == 0) {
            audioQueue.poll();
        }
        audioQueue.offer(pcm);
    }

    private static boolean containsKeyFrame(byte[] data, boolean hevc) {
        int n = data.length;
        for (int i = 0; i + 3 < n; i++) {
            int nalOffset = -1;
            if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1) {
                nalOffset = i + 3;
            } else if (i + 4 < n && data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 0 && data[i + 3] == 1) {
                nalOffset = i + 4;
            }
            if (nalOffset >= 0 && nalOffset < n) {
                if (hevc) {
                    int nalType = (data[nalOffset] >> 1) & 0x3F;
                    if ((nalType >= 16 && nalType <= 21) || nalType == 32 || nalType == 33) {
                        return true;
                    }
                } else {
                    int nalType = data[nalOffset] & 0x1F;
                    if (nalType == 5 || nalType == 7) {
                        return true;
                    }
                }
            }
        }
        return false;
    }

    private void runVideoLoop() {
        MediaCodec codec = null;
        Surface boundSurface = null;
        String boundMime = null;
        int boundW = 0;
        int boundH = 0;
        boolean needKeyFrame = true;
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();

        while (running.get()) {
            try {
                Surface s = currentSurface;
                if (s == null || !s.isValid()) {
                    releaseCodec(codec);
                    codec = null;
                    boundSurface = null;
                    boundMime = null;
                    needKeyFrame = true;
                    dropUntilKeyFrame = true;
                    Thread.sleep(30);
                    continue;
                }
                String curMime = videoMime;
                if (codec != null && (codecResetRequested || boundSurface != s
                        || !curMime.equals(boundMime)
                        || boundW != videoWidth || boundH != videoHeight)) {
                    releaseCodec(codec);
                    codec = null;
                    boundSurface = null;
                    boundMime = null;
                    needKeyFrame = true;
                    dropUntilKeyFrame = true;
                }
                VideoPacket pkt = videoQueue.poll(50, TimeUnit.MILLISECONDS);
                if (pkt == null) {
                    if (codec != null) {
                        drainVideoOutputs(codec, info);
                    }
                    continue;
                }
                if (needKeyFrame && !pkt.keyFrame) {
                    if (codec != null) {
                        drainVideoOutputs(codec, info);
                    }
                    continue;
                }
                if (codec == null) {
                    int w = Math.max(16, videoWidth);
                    int h = Math.max(16, videoHeight);
                    String mime = curMime != null ? curMime : "video/avc";
                    codec = MediaCodec.createDecoderByType(mime);
                    MediaFormat fmt = MediaFormat.createVideoFormat(mime, w, h);
                    fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Math.max(524288, w * h));
                    if (Build.VERSION.SDK_INT >= 23) {
                        try {
                            fmt.setInteger("priority", 0);
                        } catch (Throwable ignored) {
                        }
                    }
                    if (Build.VERSION.SDK_INT >= 30) {
                        try {
                            fmt.setInteger("low-latency", 1);
                        } catch (Throwable ignored) {
                        }
                    }
                    codec.configure(fmt, s, null, 0);
                    codec.start();
                    boundSurface = s;
                    boundMime = mime;
                    boundW = w;
                    boundH = h;
                    codecResetRequested = false;
                }
                int inIdx = -1;
                for (int attempt = 0; attempt < 4; attempt++) {
                    inIdx = codec.dequeueInputBuffer(15000);
                    if (inIdx >= 0) {
                        break;
                    }
                    drainVideoOutputs(codec, info);
                }
                if (inIdx >= 0) {
                    ByteBuffer inBuf = getInputBufferCompat(codec, inIdx);
                    if (inBuf != null) {
                        inBuf.clear();
                        if (pkt.data.length > inBuf.remaining()) {
                            codec.queueInputBuffer(inIdx, 0, 0, pkt.ptsUs, 0);
                            needKeyFrame = true;
                            dropUntilKeyFrame = true;
                        } else {
                            inBuf.put(pkt.data);
                            int flags = pkt.keyFrame ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0;
                            codec.queueInputBuffer(inIdx, 0, pkt.data.length, pkt.ptsUs, flags);
                            if (pkt.keyFrame) {
                                needKeyFrame = false;
                            }
                        }
                    } else {
                        needKeyFrame = true;
                        dropUntilKeyFrame = true;
                    }
                } else {
                    needKeyFrame = true;
                    dropUntilKeyFrame = true;
                }
                drainVideoOutputs(codec, info);
            } catch (InterruptedException ie) {
                break;
            } catch (Throwable ignored) {
                releaseCodec(codec);
                codec = null;
                boundSurface = null;
                boundMime = null;
                needKeyFrame = true;
                dropUntilKeyFrame = true;
                try {
                    Thread.sleep(50);
                } catch (InterruptedException ie) {
                    break;
                }
            }
        }
        releaseCodec(codec);
    }

    @SuppressWarnings("deprecation")
    private static ByteBuffer getInputBufferCompat(MediaCodec codec, int idx) {
        if (Build.VERSION.SDK_INT >= 21) {
            return codec.getInputBuffer(idx);
        }
        ByteBuffer[] bufs = codec.getInputBuffers();
        return idx >= 0 && idx < bufs.length ? bufs[idx] : null;
    }

    private static void drainVideoOutputs(MediaCodec codec, MediaCodec.BufferInfo info) {
        while (true) {
            int outIdx = codec.dequeueOutputBuffer(info, 0);
            if (outIdx >= 0) {
                codec.releaseOutputBuffer(outIdx, true);
            } else if (outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                continue;
            } else {
                break;
            }
        }
    }

    private static void releaseCodec(MediaCodec codec) {
        if (codec == null) {
            return;
        }
        try {
            codec.stop();
        } catch (Throwable ignored) {
        }
        try {
            codec.release();
        } catch (Throwable ignored) {
        }
    }

    private void runAudioLoop() {
        AudioTrack track = null;
        int curRate = 0;
        int curCh = 0;
        while (running.get()) {
            try {
                byte[] pcm = audioQueue.poll(50, TimeUnit.MILLISECONDS);
                if (pcm == null || pcm.length == 0) {
                    continue;
                }
                int rate = Math.max(8000, audioRate);
                int ch = audioChannels == 1 ? 1 : 2;
                if (track == null || curRate != rate || curCh != ch) {
                    releaseAudioTrack(track);
                    track = createAudioTrack(rate, ch);
                    if (track == null) {
                        Thread.sleep(100);
                        continue;
                    }
                    curRate = rate;
                    curCh = ch;
                    track.play();
                }
                track.write(pcm, 0, pcm.length);
            } catch (InterruptedException ie) {
                break;
            } catch (Throwable ignored) {
                releaseAudioTrack(track);
                track = null;
                try {
                    Thread.sleep(50);
                } catch (InterruptedException ie) {
                    break;
                }
            }
        }
        releaseAudioTrack(track);
    }

    @SuppressWarnings("deprecation")
    private static AudioTrack createAudioTrack(int rate, int ch) {
        int chMask = ch == 1 ? AudioFormat.CHANNEL_OUT_MONO : AudioFormat.CHANNEL_OUT_STEREO;
        int minBuf = AudioTrack.getMinBufferSize(rate, chMask, AudioFormat.ENCODING_PCM_16BIT);
        if (minBuf <= 0) {
            minBuf = rate * ch * 2 / 10;
        }
        int bufSize = Math.max(minBuf * 2, rate * ch * 2 / 5);
        if (Build.VERSION.SDK_INT >= 21) {
            AudioAttributes attrs = new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MOVIE)
                    .build();
            AudioFormat fmt = new AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(rate)
                    .setChannelMask(chMask)
                    .build();
            return new AudioTrack(attrs, fmt, bufSize, AudioTrack.MODE_STREAM,
                    AudioManager.AUDIO_SESSION_ID_GENERATE);
        }
        return new AudioTrack(AudioManager.STREAM_MUSIC, rate, chMask,
                AudioFormat.ENCODING_PCM_16BIT, bufSize, AudioTrack.MODE_STREAM);
    }

    private static void releaseAudioTrack(AudioTrack track) {
        if (track == null) {
            return;
        }
        try {
            track.pause();
        } catch (Throwable ignored) {
        }
        try {
            track.flush();
        } catch (Throwable ignored) {
        }
        try {
            track.release();
        } catch (Throwable ignored) {
        }
    }

    private static void closeQuiet(Socket s) {
        if (s != null) {
            try {
                s.close();
            } catch (Throwable ignored) {
            }
        }
    }

    private static void closeQuiet(ServerSocket ss) {
        if (ss != null) {
            try {
                ss.close();
            } catch (Throwable ignored) {
            }
        }
    }
}
