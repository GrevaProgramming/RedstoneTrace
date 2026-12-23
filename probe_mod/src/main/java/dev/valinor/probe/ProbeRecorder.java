package dev.valinor.probe;

import net.minecraft.class_310;
import net.minecraft.class_638;
import net.minecraft.class_702;
import net.minecraft.class_746;
import net.minecraft.class_761;
import org.lwjgl.opengl.GL15C;
import org.lwjgl.opengl.GL33C;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;

/**
 * Lock-free, zero-stall telemetry collector for Valinor Diagnostics.
 * Dormant (~1 nanosecond check every ~250ms) unless Valinor's active capture flag file exists.
 * Tracks per-frame CPU sub-phases, per-pass GPU timings via non-blocking GL_TIMESTAMP ring buffer
 * (frame, shadow, terrain, entities, particles, dh, composite, sr_upscale), 1 Hz scene context,
 * and coordinates ValinorSparkSampler.
 */
public final class ProbeRecorder {
    private static final long PID = ProcessHandle.current().pid();
    private static final File TMP_DIR = new File(System.getProperty("java.io.tmpdir"));
    private static final File FLAG_FILE = new File(TMP_DIR, "valinor_probe_active_" + PID + ".flag");
    private static final File OUT_FILE = new File(TMP_DIR, "valinor_probe_" + PID + ".jsonl");
    private static final File SPARK_OUT_FILE = new File(TMP_DIR, "valinor_probe_spark_" + PID + ".json");
    private static final File HUD_OUT_FILE = new File(TMP_DIR, "valinor_probe_hud_" + PID + ".json");

    private static final class HudLayerStat {
        final String name;
        final String mod;
        long calls = 0L;
        long totalNs = 0L;
        long maxNs = 0L;
        long spikes3ms = 0L;

        HudLayerStat(String name, String mod) {
            this.name = name;
            this.mod = mod;
        }
    }

    private static final java.util.IdentityHashMap<Object, HudLayerStat> HUD_LAYERS =
            new java.util.IdentityHashMap<>(32);
    private static int vanillaHudLayerSeq = 0;

    private static final boolean LIVE_PERF_SUMMARY = false;

    private static volatile boolean active = false;
    private static volatile String currentPhase = "idle";
    private static volatile long currentPhaseStartNs = 0L;
    private static volatile long currentFrameStartNs = 0L;
    private static volatile long currentFrameSeq = 0L;
    private static volatile Thread renderThread = null;

    private static long lastFlagCheckNs = 0L;
    private static long lastSceneSampleNs = 0L;
    private static BufferedWriter writer = null;

    // Frame accumulators (Render thread only)
    private static long frameCounter = 0L;
    private static long frameStartNs = 0L;
    private static long tickAccumNs = 0L;
    private static long tickStartNs = 0L;
    private static long gameRenderStartNs = 0L;
    private static long gameRenderAccumNs = 0L;
    private static long worldStartNs = 0L;
    private static long worldAccumNs = 0L;
    private static long hudStartNs = 0L;
    private static long hudAccumNs = 0L;
    private static long screenStartNs = 0L;
    private static long screenAccumNs = 0L;
    private static long swapStartNs = 0L;
    private static long swapAccumNs = 0L;

    // Sub-phase accumulators (Render thread only)
    private static int shadowDepth = 0;
    private static long shadowStartNs = 0L;
    private static long shadowAccumNs = 0L;

    private static long terrainStartNs = 0L;
    private static long terrainAccumNs = 0L;

    private static int entityDepth = 0;
    private static long entitiesStartNs = 0L;
    private static long entitiesAccumNs = 0L;

    private static long particlesStartNs = 0L;
    private static long particlesAccumNs = 0L;

    private static int dhDepth = 0;
    private static long dhStartNs = 0L;
    private static long dhAccumNs = 0L;

    private static int compositeDepth = 0;
    private static int compositePassInFrame = 0;
    private static long compositeStartNs = 0L;
    private static long compositeAccumNs = 0L;

    private static long srUpscaleStartNs = 0L;
    private static long srUpscaleAccumNs = 0L;

    private static double cachedHeapUsedMb = 0.0;

    // 4-slot non-blocking GL_TIMESTAMP ring buffer for simultaneous per-pass GPU attribution.
    // Span indices per frame:
    //  0: full frame
    //  1: shadow
    //  2..4: terrain layers (up to 3 layers per frame: solid/cutout/translucent)
    //  5: entities
    //  6: particles
    //  7: dh
    //  8..11: composite passes (begin/prepare/deferred/composite/final — up to 4 passes summed)
    // 12: sr_upscale
    private static final int RING_SIZE = 4;
    private static final int NUM_SPANS = 13;
    private static final int QUERIES_PER_SLOT = NUM_SPANS * 2;
    private static final int SPAN_FRAME = 0;
    private static final int SPAN_SHADOW = 1;
    private static final int SPAN_TERRAIN_BASE = 2;
    private static final int SPAN_TERRAIN_MAX = 3;
    private static final int SPAN_ENTITIES = 5;
    private static final int SPAN_PARTICLES = 6;
    private static final int SPAN_DH = 7;
    private static final int SPAN_COMP_BASE = 8;
    private static final int SPAN_COMP_MAX = 4;
    private static final int SPAN_SR = 12;

    private static int[] glQueries = null;
    private static boolean glTimestampSupported = true;
    private static final int[] slotSpanMask = new int[RING_SIZE];
    private static final long[] slotFrameNum = new long[RING_SIZE];
    private static final boolean[] slotValid = new boolean[RING_SIZE];
    private static int ringIdx = 0;
    private static boolean stampThisFrame = false;
    private static int terrainSpanCount = 0;

    // Last harvested GPU pass timings (from 3 frames earlier, tagged with lastGpuForFrame)
    private static long lastGpuForFrame = -1L;
    private static double lastGlGpuMs = -1.0;
    private static double lastGpuShadowMs = -1.0;
    private static double lastGpuTerrainMs = -1.0;
    private static double lastGpuEntitiesMs = -1.0;
    private static double lastGpuParticlesMs = -1.0;
    private static double lastGpuDhMs = -1.0;
    private static double lastGpuCompositeMs = -1.0;
    private static double lastGpuSrMs = -1.0;

    private static final StringBuilder LINE_BUF = new StringBuilder(512);

    // Lightweight 10-second rolling summary for in-world performance attribution when !active
    private static long liveLastReportNs = 0L;
    private static long liveFrameSeq = 0L;
    private static int liveWorldFrames = 0;
    private static double liveSumFrameMs = 0.0;
    private static double liveSumTickMs = 0.0;
    private static double liveSumShadowMs = 0.0;
    private static double liveSumTerrainMs = 0.0;
    private static double liveSumDhMs = 0.0;
    private static double liveSumEntitiesMs = 0.0;
    private static double liveSumParticlesMs = 0.0;
    private static double liveSumCompositeMs = 0.0;
    private static double liveSumSrCpuMs = 0.0;
    private static double liveSumGuiMs = 0.0;
    private static double liveSumSwapMs = 0.0;
    // Live GPU rolling sums: 0=full, 1=sr, 2=shadow, 3=dh, 4=composite, 5=terrain, 6=entities, 7=particles
    private static final double[] liveGpuSum = new double[8];
    private static final int[] liveGpuCnt = new int[8];

    private static double round3(double v) {
        return Math.round(v * 1000.0) / 1000.0;
    }

    private ProbeRecorder() {}

    public static boolean isActive() {
        return active;
    }

    public static boolean isInShadowPass() {
        return shadowDepth > 0;
    }

    public static String getCurrentPhase() {
        return currentPhase;
    }

    public static long getCurrentPhaseStartNs() {
        return currentPhaseStartNs;
    }

    public static long getCurrentFrameStartNs() {
        return currentFrameStartNs;
    }

    public static long getCurrentFrameSeq() {
        return currentFrameSeq;
    }

    private static boolean refreshActiveState(long nowNs) {
        if ((nowNs - lastFlagCheckNs) < 250_000_000L) {
            return active;
        }
        lastFlagCheckNs = nowNs;
        boolean wantActive = FLAG_FILE.exists();
        if (wantActive && !active) {
            renderThread = Thread.currentThread();
            openWriter(nowNs);
            active = true;
            ValinorSparkSampler.start(renderThread, SPARK_OUT_FILE);
        } else if (!wantActive && active) {
            active = false;
            currentPhase = "idle";
            currentFrameStartNs = 0L;
            currentFrameSeq = 0L;
            ValinorSparkSampler.stopAndFlush();
            closeWriter();
        }
        return active;
    }

    private static void openWriter(long nowNs) {
        try {
            if (writer != null) {
                writer.close();
            }
            writer = new BufferedWriter(
                new OutputStreamWriter(new FileOutputStream(OUT_FILE, false), StandardCharsets.UTF_8),
                65536
            );
            HUD_LAYERS.clear();
            vanillaHudLayerSeq = 0;
            frameCounter = 0L;
            lastSceneSampleNs = 0L;
            lastGpuForFrame = -1L;
            lastGlGpuMs = -1.0;
            lastGpuShadowMs = -1.0;
            lastGpuTerrainMs = -1.0;
            lastGpuEntitiesMs = -1.0;
            lastGpuParticlesMs = -1.0;
            lastGpuDhMs = -1.0;
            lastGpuCompositeMs = -1.0;
            lastGpuSrMs = -1.0;
            for (int i = 0; i < RING_SIZE; i++) {
                slotValid[i] = false;
                slotSpanMask[i] = 0;
                slotFrameNum[i] = -1L;
            }
            Runtime rt = Runtime.getRuntime();
            cachedHeapUsedMb = (rt.totalMemory() - rt.freeMemory()) / (1024.0 * 1024.0);
            // Emit one-time clock anchor header (0 ns per-frame cost) for exact offline join with PresentMon/JFR
            double monoS = nowNs / 1_000_000_000.0;
            double wallS = System.currentTimeMillis() / 1000.0;
            writer.write("{\"type\":\"meta\",\"pid\":" + PID
                + ",\"ts_mono_s\":" + (Math.round(monoS * 1_000_000.0) / 1_000_000.0)
                + ",\"ts_wall_s\":" + (Math.round(wallS * 1000.0) / 1000.0)
                + ",\"gpu_method\":\"GL_TIMESTAMP\",\"ring_size\":" + RING_SIZE + "}\n");
            writer.flush();
        } catch (Throwable ignored) {
            writer = null;
        }
    }

    private static void closeWriter() {
        try {
            if (!HUD_LAYERS.isEmpty()) {
                writeHudSummaryJson();
            }
        } catch (Throwable ignored) {
        }
        try {
            if (writer != null) {
                writer.flush();
                writer.close();
            }
        } catch (Throwable ignored) {
        } finally {
            writer = null;
        }
    }

    public static void recordHudLayer(Object layer, long elapsedNs) {
        if (layer == null || elapsedNs < 0L) return;
        HudLayerStat st = HUD_LAYERS.get(layer);
        if (st == null) {
            String cls = layer.getClass().getName();
            String name;
            String mod;
            if (cls.startsWith("net.minecraft.class_329")) {
                name = "vanilla_hud_layer_" + (vanillaHudLayerSeq++);
                mod = "minecraft_vanilla";
            } else if (cls.contains("HudRenderCallback") || cls.startsWith("net.fabricmc.fabric.")) {
                name = "fabric_hud_callback";
                mod = "fabric_api";
            } else {
                int cut = cls.indexOf("$$");
                String base = (cut > 0) ? cls.substring(0, cut) : cls;
                int dot = base.lastIndexOf('.');
                name = (dot >= 0 && dot + 1 < base.length()) ? base.substring(dot + 1) : base;
                String mapped = ValinorSparkSampler.mapClassToMod(cls);
                mod = (mapped != null) ? mapped : "unknown";
            }
            st = new HudLayerStat(name, mod);
            HUD_LAYERS.put(layer, st);
        }
        st.calls++;
        st.totalNs += elapsedNs;
        if (elapsedNs > st.maxNs) st.maxNs = elapsedNs;
        if (elapsedNs >= 3_000_000L) st.spikes3ms++;
    }

    private static void writeHudSummaryJson() {
        if (HUD_LAYERS.isEmpty()) return;
        java.util.List<HudLayerStat> list = new java.util.ArrayList<>(HUD_LAYERS.values());
        list.sort((a, b) -> Long.compare(b.totalNs, a.totalNs));
        long sumNs = 0L;
        for (HudLayerStat st : list) {
            sumNs += st.totalNs;
        }
        double sumMs = Math.max(0.001, sumNs / 1_000_000.0);
        try (BufferedWriter hw = new BufferedWriter(
                new OutputStreamWriter(new FileOutputStream(HUD_OUT_FILE, false), StandardCharsets.UTF_8), 16384)) {
            StringBuilder sb = new StringBuilder(4096);
            sb.append("{\n  \"layers\": [\n");
            int lim = Math.min(20, list.size());
            for (int i = 0; i < lim; i++) {
                HudLayerStat st = list.get(i);
                double totalMs = st.totalNs / 1_000_000.0;
                double meanMs = st.calls > 0 ? (totalMs / st.calls) : 0.0;
                double maxMs = st.maxNs / 1_000_000.0;
                double pct = Math.min(100.0, (totalMs / sumMs) * 100.0);
                sb.append("    {")
                  .append("\"name\": \"").append(escJson(st.name)).append("\", ")
                  .append("\"mod\": \"").append(escJson(st.mod)).append("\", ")
                  .append("\"calls\": ").append(st.calls).append(", ")
                  .append("\"total_ms\": ").append(round3(totalMs)).append(", ")
                  .append("\"mean_ms\": ").append(round3(meanMs)).append(", ")
                  .append("\"max_ms\": ").append(round3(maxMs)).append(", ")
                  .append("\"spikes_3ms\": ").append(st.spikes3ms).append(", ")
                  .append("\"pct_of_hud\": ").append(Math.round(pct * 10.0) / 10.0)
                  .append("}").append(i + 1 < lim ? ",\n" : "\n");
            }
            sb.append("  ]\n}\n");
            hw.write(sb.toString());
            hw.flush();
        } catch (Throwable ignored) {
        }
    }

    private static void ensureGlQueries() {
        if (glQueries != null || !glTimestampSupported) {
            return;
        }
        try {
            glQueries = new int[RING_SIZE * QUERIES_PER_SLOT];
            GL15C.glGenQueries(glQueries);
        } catch (Throwable ignored) {
            glQueries = null;
            glTimestampSupported = false;
        }
    }

    private static boolean isTracking() {
        return active || LIVE_PERF_SUMMARY;
    }

    private static void stampBegin(int span) {
        if (!stampThisFrame || glQueries == null || span < 0 || span >= NUM_SPANS) return;
        int bit = 1 << span;
        if ((slotSpanMask[ringIdx] & bit) != 0) return; // already stamped start for this span
        try {
            int qid = glQueries[ringIdx * QUERIES_PER_SLOT + span * 2];
            GL33C.glQueryCounter(qid, GL33C.GL_TIMESTAMP);
            slotSpanMask[ringIdx] |= bit;
        } catch (Throwable ignored) {
            glTimestampSupported = false;
            stampThisFrame = false;
        }
    }

    private static void stampEnd(int span) {
        if (!stampThisFrame || glQueries == null || span < 0 || span >= NUM_SPANS) return;
        int bit = 1 << span;
        if ((slotSpanMask[ringIdx] & bit) == 0) return; // start was not stamped
        int endBit = 1 << (span + NUM_SPANS);
        if ((slotSpanMask[ringIdx] & endBit) != 0) return;
        try {
            int qid = glQueries[ringIdx * QUERIES_PER_SLOT + span * 2 + 1];
            GL33C.glQueryCounter(qid, GL33C.GL_TIMESTAMP);
            slotSpanMask[ringIdx] |= endBit;
        } catch (Throwable ignored) {
            glTimestampSupported = false;
            stampThisFrame = false;
        }
    }

    private static double readSpanMs(int slot, int span) {
        int mask = slotSpanMask[slot];
        int req = (1 << span) | (1 << (span + NUM_SPANS));
        if ((mask & req) != req) return -1.0;
        int base = slot * QUERIES_PER_SLOT + span * 2;
        long t0 = GL33C.glGetQueryObjecti64(glQueries[base], GL15C.GL_QUERY_RESULT);
        long t1 = GL33C.glGetQueryObjecti64(glQueries[base + 1], GL15C.GL_QUERY_RESULT);
        if (t1 < t0) return -1.0;
        double ms = (t1 - t0) / 1_000_000.0;
        return (ms >= 0.0 && ms < 500.0) ? ms : -1.0;
    }

    private static void harvestOldestGpuSlot() {
        if (glQueries == null) return;
        int readSlot = (ringIdx + 1) % RING_SIZE;
        if (!slotValid[readSlot]) return;
        int mask = slotSpanMask[readSlot];
        int frameReq = (1 << SPAN_FRAME) | (1 << (SPAN_FRAME + NUM_SPANS));
        if ((mask & frameReq) != frameReq) {
            slotValid[readSlot] = false;
            return;
        }
        try {
            // Check availability of the final frame-end timestamp (guaranteed last in GPU queue for this slot)
            int endQid = glQueries[readSlot * QUERIES_PER_SLOT + SPAN_FRAME * 2 + 1];
            if (GL15C.glGetQueryObjecti(endQid, GL15C.GL_QUERY_RESULT_AVAILABLE) == 0) {
                return; // not ready yet — never block!
            }
            double gFull = readSpanMs(readSlot, SPAN_FRAME);
            double gShad = readSpanMs(readSlot, SPAN_SHADOW);
            double gEnt = readSpanMs(readSlot, SPAN_ENTITIES);
            double gPart = readSpanMs(readSlot, SPAN_PARTICLES);
            double gDh = readSpanMs(readSlot, SPAN_DH);
            double gSr = readSpanMs(readSlot, SPAN_SR);

            double gTerr = -1.0;
            for (int k = 0; k < SPAN_TERRAIN_MAX; k++) {
                double v = readSpanMs(readSlot, SPAN_TERRAIN_BASE + k);
                if (v >= 0.0) {
                    gTerr = (gTerr < 0.0) ? v : (gTerr + v);
                }
            }

            double gCompAll = -1.0;
            for (int k = 0; k < SPAN_COMP_MAX; k++) {
                double v = readSpanMs(readSlot, SPAN_COMP_BASE + k);
                if (v >= 0.0) {
                    gCompAll = (gCompAll < 0.0) ? v : (gCompAll + v);
                }
            }
            double gCompNet = (gCompAll >= 0.0 && gSr >= 0.0) ? Math.max(0.0, gCompAll - gSr) : gCompAll;

            long fNum = slotFrameNum[readSlot];
            slotValid[readSlot] = false;

            if (gFull >= 0.0) {
                lastGpuForFrame = fNum;
                lastGlGpuMs = gFull;
                lastGpuShadowMs = gShad;
                lastGpuTerrainMs = gTerr;
                lastGpuEntitiesMs = gEnt;
                lastGpuParticlesMs = gPart;
                lastGpuDhMs = gDh;
                lastGpuCompositeMs = gCompNet;
                lastGpuSrMs = gSr;

                if (!active) {
                    accumLiveGpu(0, gFull);
                    accumLiveGpu(1, gSr);
                    accumLiveGpu(2, gShad);
                    accumLiveGpu(3, gDh);
                    accumLiveGpu(4, gCompNet);
                    accumLiveGpu(5, gTerr);
                    accumLiveGpu(6, gEnt);
                    accumLiveGpu(7, gPart);
                }
            }
        } catch (Throwable ignored) {
            slotValid[readSlot] = false;
        }
    }

    private static void accumLiveGpu(int idx, double val) {
        if (val >= 0.0 && val < 500.0) {
            liveGpuSum[idx] += val;
            liveGpuCnt[idx]++;
        }
    }

    public static void onTickStart() {
        long now = System.nanoTime();
        refreshActiveState(now);
        if (!isTracking()) return;
        tickStartNs = now;
        currentPhaseStartNs = now;
        currentPhase = "tick";
    }

    public static void onTickEnd() {
        if (!isTracking() || tickStartNs == 0L) return;
        tickAccumNs += Math.max(0L, System.nanoTime() - tickStartNs);
        tickStartNs = 0L;
        currentPhaseStartNs = System.nanoTime();
        currentPhase = "frame_misc";
    }

    public static void onGameRenderStart() {
        if (!isTracking()) return;
        gameRenderStartNs = System.nanoTime();
        currentPhase = "render_setup";
        if (stampThisFrame) {
            stampBegin(SPAN_FRAME);
        }
    }

    public static void onGameRenderEnd() {
        if (!isTracking() || gameRenderStartNs == 0L) return;
        if (stampThisFrame && glQueries != null) {
            stampEnd(SPAN_FRAME);
            slotValid[ringIdx] = true;
            ringIdx = (ringIdx + 1) % RING_SIZE;
            stampThisFrame = false;
        }
        gameRenderAccumNs += Math.max(0L, System.nanoTime() - gameRenderStartNs);
        gameRenderStartNs = 0L;
        currentPhase = "frame_other";
    }

    public static void onRenderWorldStart() {
        if (!isTracking()) return;
        worldStartNs = System.nanoTime();
        currentPhase = "world";
    }

    public static void onRenderWorldEnd() {
        if (!isTracking() || worldStartNs == 0L) return;
        worldAccumNs += Math.max(0L, System.nanoTime() - worldStartNs);
        worldStartNs = 0L;
        currentPhase = "render_setup";
    }

    public static void onHudStart() {
        if (!isTracking()) return;
        hudStartNs = System.nanoTime();
        currentPhase = "hud";
    }

    public static void onHudEnd() {
        if (!isTracking() || hudStartNs == 0L) return;
        hudAccumNs += Math.max(0L, System.nanoTime() - hudStartNs);
        hudStartNs = 0L;
        currentPhase = "render_setup";
    }

    public static void onScreenStart() {
        if (!isTracking()) return;
        screenStartNs = System.nanoTime();
        currentPhase = "screen";
    }

    public static void onScreenEnd() {
        if (!isTracking() || screenStartNs == 0L) return;
        screenAccumNs += Math.max(0L, System.nanoTime() - screenStartNs);
        screenStartNs = 0L;
        currentPhase = "render_setup";
    }

    public static void onShadowStart() {
        if (!isTracking()) return;
        if (shadowDepth++ == 0) {
            shadowStartNs = System.nanoTime();
            currentPhase = "shadow";
            stampBegin(SPAN_SHADOW);
        }
    }

    public static void onShadowEnd() {
        if (!isTracking() || shadowDepth <= 0) return;
        if (--shadowDepth == 0 && shadowStartNs != 0L) {
            stampEnd(SPAN_SHADOW);
            shadowAccumNs += Math.max(0L, System.nanoTime() - shadowStartNs);
            shadowStartNs = 0L;
            currentPhase = "world";
        }
    }

    public static void onTerrainStart() {
        if (!isTracking() || shadowDepth > 0) return;
        terrainStartNs = System.nanoTime();
        currentPhase = "terrain";
        if (terrainSpanCount < SPAN_TERRAIN_MAX) {
            stampBegin(SPAN_TERRAIN_BASE + terrainSpanCount);
        }
    }

    public static void onTerrainEnd() {
        if (!isTracking() || shadowDepth > 0 || terrainStartNs == 0L) return;
        if (terrainSpanCount < SPAN_TERRAIN_MAX) {
            stampEnd(SPAN_TERRAIN_BASE + terrainSpanCount);
            terrainSpanCount++;
        }
        terrainAccumNs += Math.max(0L, System.nanoTime() - terrainStartNs);
        terrainStartNs = 0L;
        currentPhase = "world";
    }

    public static void onEntityStart() {
        if (!isTracking() || shadowDepth > 0) return;
        if (entityDepth++ == 0) {
            entitiesStartNs = System.nanoTime();
            currentPhase = "entities";
            stampBegin(SPAN_ENTITIES);
        }
    }

    public static void onEntityEnd() {
        if (!isTracking() || shadowDepth > 0 || entityDepth <= 0) return;
        if (--entityDepth == 0 && entitiesStartNs != 0L) {
            stampEnd(SPAN_ENTITIES);
            entitiesAccumNs += Math.max(0L, System.nanoTime() - entitiesStartNs);
            entitiesStartNs = 0L;
            currentPhase = "world";
        }
    }

    public static void onParticlesStart() {
        if (!isTracking() || shadowDepth > 0) return;
        particlesStartNs = System.nanoTime();
        currentPhase = "particles";
        stampBegin(SPAN_PARTICLES);
    }

    public static void onParticlesEnd() {
        if (!isTracking() || shadowDepth > 0 || particlesStartNs == 0L) return;
        stampEnd(SPAN_PARTICLES);
        particlesAccumNs += Math.max(0L, System.nanoTime() - particlesStartNs);
        particlesStartNs = 0L;
        currentPhase = "world";
    }

    public static void onDhStart() {
        if (!isTracking() || shadowDepth > 0) return;
        if (dhDepth++ == 0) {
            dhStartNs = System.nanoTime();
            currentPhase = "distant_horizons";
            stampBegin(SPAN_DH);
        }
    }

    public static void onDhEnd() {
        if (!isTracking() || shadowDepth > 0 || dhDepth <= 0) return;
        if (--dhDepth == 0 && dhStartNs != 0L) {
            stampEnd(SPAN_DH);
            dhAccumNs += Math.max(0L, System.nanoTime() - dhStartNs);
            dhStartNs = 0L;
            currentPhase = "world";
        }
    }

    public static void onCompositeStart() {
        if (!isTracking()) return;
        if (compositeDepth++ == 0) {
            compositeStartNs = System.nanoTime();
            currentPhase = "composite";
            if (compositePassInFrame < SPAN_COMP_MAX) {
                stampBegin(SPAN_COMP_BASE + compositePassInFrame);
            }
            compositePassInFrame++;
        }
    }

    public static void onCompositeEnd() {
        if (!isTracking() || compositeDepth <= 0) return;
        if (--compositeDepth == 0 && compositeStartNs != 0L) {
            int idx = compositePassInFrame - 1;
            if (idx >= 0 && idx < SPAN_COMP_MAX) {
                stampEnd(SPAN_COMP_BASE + idx);
            }
            compositeAccumNs += Math.max(0L, System.nanoTime() - compositeStartNs);
            compositeStartNs = 0L;
            currentPhase = "world";
        }
    }

    public static void onSrUpscaleStart() {
        if (!isTracking()) return;
        srUpscaleStartNs = System.nanoTime();
        currentPhase = "sr_upscale";
        stampBegin(SPAN_SR);
    }

    public static void onSrUpscaleEnd() {
        if (!isTracking() || srUpscaleStartNs == 0L) return;
        stampEnd(SPAN_SR);
        srUpscaleAccumNs += Math.max(0L, System.nanoTime() - srUpscaleStartNs);
        srUpscaleStartNs = 0L;
        currentPhase = (compositeDepth > 0) ? "composite" : "world";
    }

    public static void onSwapStart() {
        if (!isTracking()) return;
        swapStartNs = System.nanoTime();
        currentPhase = "swap";
    }

    public static void onSwapEnd() {
        if (!isTracking() || swapStartNs == 0L) return;
        swapAccumNs += Math.max(0L, System.nanoTime() - swapStartNs);
        swapStartNs = 0L;
        currentPhase = "idle";
    }

    public static void onFrameStart() {
        long now = System.nanoTime();
        refreshActiveState(now);
        if (!isTracking()) return;
        frameStartNs = now;
        currentFrameStartNs = now;
        currentFrameSeq = active ? (frameCounter + 1L) : (liveFrameSeq + 1L);
        currentPhase = "frame_start";
        liveFrameSeq++;

        // Reset depth guards in case an exception skipped a RETURN hook
        shadowDepth = 0;
        entityDepth = 0;
        dhDepth = 0;
        compositeDepth = 0;
        compositePassInFrame = 0;
        terrainSpanCount = 0;

        ensureGlQueries();
        harvestOldestGpuSlot();
        // Stamp 1 in 12 frames both during active capture and passive gameplay so CPU phase timers
        // capture 100% of frames while GL_TIMESTAMP queries minimize driver overhead (~3-5 GPU samples/sec).
        stampThisFrame = (glQueries != null) && (active ? ((frameCounter % 12L) == 0L) : ((liveFrameSeq % 12L) == 0L));
        if (stampThisFrame) {
            slotSpanMask[ringIdx] = 0;
            slotFrameNum[ringIdx] = currentFrameSeq;
            slotValid[ringIdx] = false;
        }
    }

    public static void onFrameEnd() {
        onFrameEnd(null);
    }

    public static void onFrameEnd(Object mcClientObj) {
        if (!isTracking() || frameStartNs == 0L) return;
        long now = System.nanoTime();
        if (stampThisFrame) {
            // GameRenderer.render did not run on this frame; avoid publishing an incomplete GPU slot.
            stampThisFrame = false;
        }

        double renderMs = (now - frameStartNs) / 1_000_000.0;
        double tickMs = tickAccumNs / 1_000_000.0;
        double gameRenderMs = gameRenderAccumNs / 1_000_000.0;
        double worldMs = worldAccumNs / 1_000_000.0;
        double hudMs = hudAccumNs / 1_000_000.0;
        double screenMs = screenAccumNs / 1_000_000.0;
        double swapMs = swapAccumNs / 1_000_000.0;
        double shadowMs = shadowAccumNs / 1_000_000.0;
        double terrainMs = terrainAccumNs / 1_000_000.0;
        double entitiesMs = entitiesAccumNs / 1_000_000.0;
        double particlesMs = particlesAccumNs / 1_000_000.0;
        double dhMs = dhAccumNs / 1_000_000.0;
        double srUpscaleMs = srUpscaleAccumNs / 1_000_000.0;
        double compositeMs = Math.max(0.0, (compositeAccumNs - srUpscaleAccumNs) / 1_000_000.0);
        double renderSetupMs = gameRenderMs > 0.0 ? Math.max(0.0, gameRenderMs - worldMs - hudMs - screenMs) : 0.0;
        double frameOtherMs = gameRenderMs > 0.0
                ? Math.max(0.0, renderMs - gameRenderMs - swapMs - tickMs)
                : Math.max(0.0, renderMs - worldMs - swapMs - tickMs - hudMs - screenMs);
        double guiMs = Math.max(0.0, renderMs - worldMs - swapMs - tickMs);
        double tsMonoS = now / 1_000_000_000.0;

        tickAccumNs = 0L;
        gameRenderStartNs = 0L;
        gameRenderAccumNs = 0L;
        worldAccumNs = 0L;
        hudStartNs = 0L;
        hudAccumNs = 0L;
        screenStartNs = 0L;
        screenAccumNs = 0L;
        swapAccumNs = 0L;
        shadowAccumNs = 0L;
        terrainAccumNs = 0L;
        entitiesAccumNs = 0L;
        particlesAccumNs = 0L;
        dhAccumNs = 0L;
        compositeAccumNs = 0L;
        srUpscaleAccumNs = 0L;
        frameStartNs = 0L;
        currentFrameStartNs = 0L;
        currentPhase = "idle";

        if (!active) {
            if (worldMs > 0.5) {
                liveWorldFrames++;
                liveSumFrameMs += renderMs;
                liveSumTickMs += tickMs;
                liveSumShadowMs += shadowMs;
                liveSumTerrainMs += terrainMs;
                liveSumDhMs += dhMs;
                liveSumEntitiesMs += entitiesMs;
                liveSumParticlesMs += particlesMs;
                liveSumCompositeMs += compositeMs;
                liveSumSrCpuMs += srUpscaleMs;
                liveSumGuiMs += guiMs;
                liveSumSwapMs += swapMs;
            }
            if (liveLastReportNs == 0L) {
                liveLastReportNs = now;
            } else if ((now - liveLastReportNs) >= 10_000_000_000L) {
                if (liveWorldFrames >= 30) {
                    double n = liveWorldFrames;
                    double avgFrame = liveSumFrameMs / n;
                    double fps = avgFrame > 0.01 ? (1000.0 / avgFrame) : 0.0;
                    double gFull = liveGpuCnt[0] > 0 ? liveGpuSum[0] / liveGpuCnt[0] : -1.0;
                    double gSr = liveGpuCnt[1] > 0 ? liveGpuSum[1] / liveGpuCnt[1] : -1.0;
                    double gShad = liveGpuCnt[2] > 0 ? liveGpuSum[2] / liveGpuCnt[2] : -1.0;
                    double gDh = liveGpuCnt[3] > 0 ? liveGpuSum[3] / liveGpuCnt[3] : -1.0;
                    double gComp = liveGpuCnt[4] > 0 ? liveGpuSum[4] / liveGpuCnt[4] : -1.0;
                    double gTerr = liveGpuCnt[5] > 0 ? liveGpuSum[5] / liveGpuCnt[5] : -1.0;
                    double gEnt = liveGpuCnt[6] > 0 ? liveGpuSum[6] / liveGpuCnt[6] : -1.0;
                    double gPart = liveGpuCnt[7] > 0 ? liveGpuSum[7] / liveGpuCnt[7] : -1.0;
                    System.out.println(String.format(
                        java.util.Locale.ROOT,
                        "[ValinorPerf] fps=%.1f frame=%.2fms | gpu: total=%.2f shadow=%.2f terr=%.2f ent=%.2f part=%.2f dh=%.2f comp=%.2f sr=%.2f | cpu: tick=%.2f shadow=%.2f terr=%.2f dh=%.2f ent=%.2f part=%.2f comp=%.2f sr=%.2f gui=%.2f swap=%.2f (n=%d)",
                        fps, avgFrame, gFull, gShad, gTerr, gEnt, gPart, gDh, gComp, gSr,
                        liveSumTickMs / n, liveSumShadowMs / n, liveSumTerrainMs / n,
                        liveSumDhMs / n, liveSumEntitiesMs / n, liveSumParticlesMs / n,
                        liveSumCompositeMs / n, liveSumSrCpuMs / n, liveSumGuiMs / n, liveSumSwapMs / n,
                        liveWorldFrames
                    ));
                }
                liveLastReportNs = now;
                liveWorldFrames = 0;
                liveSumFrameMs = 0.0;
                liveSumTickMs = 0.0;
                liveSumShadowMs = 0.0;
                liveSumTerrainMs = 0.0;
                liveSumDhMs = 0.0;
                liveSumEntitiesMs = 0.0;
                liveSumParticlesMs = 0.0;
                liveSumCompositeMs = 0.0;
                liveSumSrCpuMs = 0.0;
                liveSumGuiMs = 0.0;
                liveSumSwapMs = 0.0;
                for (int i = 0; i < liveGpuSum.length; i++) {
                    liveGpuSum[i] = 0.0;
                    liveGpuCnt[i] = 0;
                }
            }
            return;
        }

        frameCounter++;
        if ((frameCounter % 10L) == 0L) {
            Runtime rt = Runtime.getRuntime();
            cachedHeapUsedMb = (rt.totalMemory() - rt.freeMemory()) / (1024.0 * 1024.0);
        }

        BufferedWriter w = writer;
        if (w != null) {
            try {
                LINE_BUF.setLength(0);
                LINE_BUF.append("{\"ts_mono_s\":").append(Math.round(tsMonoS * 1_000_000.0) / 1_000_000.0)
                        .append(",\"frame\":").append(frameCounter)
                        .append(",\"render_ms\":").append(round3(renderMs))
                        .append(",\"tick_ms\":").append(round3(tickMs))
                        .append(",\"world_ms\":").append(round3(worldMs))
                        .append(",\"shadow_ms\":").append(round3(shadowMs))
                        .append(",\"terrain_ms\":").append(round3(terrainMs))
                        .append(",\"entities_ms\":").append(round3(entitiesMs))
                        .append(",\"particles_ms\":").append(round3(particlesMs))
                        .append(",\"dh_ms\":").append(round3(dhMs))
                        .append(",\"composite_ms\":").append(round3(compositeMs))
                        .append(",\"sr_upscale_ms\":").append(round3(srUpscaleMs))
                        .append(",\"hud_ms\":").append(round3(hudMs))
                        .append(",\"screen_ms\":").append(round3(screenMs))
                        .append(",\"render_setup_ms\":").append(round3(renderSetupMs))
                        .append(",\"frame_other_ms\":").append(round3(frameOtherMs))
                        .append(",\"gui_ms\":").append(round3(guiMs))
                        .append(",\"swap_ms\":").append(round3(swapMs))
                        .append(",\"gl_gpu_ms\":").append(round3(lastGlGpuMs))
                        .append(",\"gpu_for_frame\":").append(lastGpuForFrame)
                        .append(",\"gpu_shadow_ms\":").append(round3(lastGpuShadowMs))
                        .append(",\"gpu_terrain_ms\":").append(round3(lastGpuTerrainMs))
                        .append(",\"gpu_entities_ms\":").append(round3(lastGpuEntitiesMs))
                        .append(",\"gpu_particles_ms\":").append(round3(lastGpuParticlesMs))
                        .append(",\"gpu_dh_ms\":").append(round3(lastGpuDhMs))
                        .append(",\"gpu_composite_ms\":").append(round3(lastGpuCompositeMs))
                        .append(",\"gpu_sr_ms\":").append(round3(lastGpuSrMs))
                        .append(",\"heap_used_mb\":").append(Math.round(cachedHeapUsedMb * 10.0) / 10.0)
                        .append("}\n");
                w.write(LINE_BUF.toString());

                // 0.25 Hz scene context snapshot during active capture only (<0.001 ms/frame amortized)
                if (mcClientObj instanceof class_310 && (lastSceneSampleNs == 0L || (now - lastSceneSampleNs) >= 4_000_000_000L)) {
                    lastSceneSampleNs = now;
                    writeSceneSnapshot(w, (class_310) mcClientObj, tsMonoS);
                }

                if ((frameCounter % 240L) == 0L) {
                    w.flush();
                }
            } catch (Throwable ignored) {
            }
        }
    }

    private static void writeSceneSnapshot(BufferedWriter w, class_310 mc, double tsMonoS) {
        try {
            class_638 world = mc.field_1687;
            class_746 player = mc.field_1724;
            if (world == null || player == null) return;
            String dim = "";
            try {
                dim = world.method_27983().method_29177().toString();
            } catch (Throwable ignored) {}
            String biome = "";
            try {
                biome = world.method_23753(player.method_24515()).method_55840();
            } catch (Throwable ignored) {}
            int cx = ((int) Math.floor(player.method_23317())) >> 4;
            int cy = (int) Math.floor(player.method_23318());
            int cz = ((int) Math.floor(player.method_23321())) >> 4;
            boolean raining = false;
            boolean thundering = false;
            try {
                raining = world.method_8430(1.0f) > 0.2f;
                thundering = world.method_8546();
            } catch (Throwable ignored) {}
            String entDbg = "";
            String chunkDbg = "";
            class_761 wr = mc.field_1769;
            if (wr != null) {
                try { entDbg = wr.method_3272(); } catch (Throwable ignored) {}
                try { chunkDbg = wr.method_3289(); } catch (Throwable ignored) {}
            }
            String partDbg = "";
            class_702 pm = mc.field_1713;
            if (pm != null) {
                try { partDbg = pm.method_3052(); } catch (Throwable ignored) {}
            }
            LINE_BUF.setLength(0);
            LINE_BUF.append("{\"type\":\"scene\",\"ts_mono_s\":").append(Math.round(tsMonoS * 1000.0) / 1000.0)
                    .append(",\"frame\":").append(frameCounter)
                    .append(",\"dim\":\"").append(escJson(dim))
                    .append("\",\"biome\":\"").append(escJson(biome))
                    .append("\",\"cx\":").append(cx).append(",\"y\":").append(cy).append(",\"cz\":").append(cz)
                    .append(",\"rain\":").append(raining).append(",\"thunder\":").append(thundering)
                    .append(",\"entities_dbg\":\"").append(escJson(entDbg))
                    .append("\",\"chunks_dbg\":\"").append(escJson(chunkDbg))
                    .append("\",\"particles_dbg\":\"").append(escJson(partDbg))
                    .append("\"}\n");
            w.write(LINE_BUF.toString());
        } catch (Throwable ignored) {
        }
    }

    private static String escJson(String s) {
        if (s == null || s.isEmpty()) return "";
        StringBuilder sb = new StringBuilder(s.length() + 4);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"' || c == '\\') sb.append('\\').append(c);
            else if (c >= 0x20) sb.append(c);
        }
        return sb.toString();
    }
}
