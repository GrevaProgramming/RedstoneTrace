package dev.valinor.probe;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Spark-inspired ultra-lightweight Render-thread stack sampler.
 * Dormant unless ProbeRecorder is actively capturing.
 * Adaptive cadence: waits 2.5s after capture start to avoid early handshake bursts, skips idle
 * baseline frames (<25ms), samples active baseline frames (<40ms) every 300ms (weighted 3x),
 * and samples slow/hitch frames (>=40ms) every 100ms.
 * Captures mod hotspots, HUD-phase hotspots, 3-frame caller chains (to expose mod callers behind
 * vanilla helpers), and frame-tagged hitch snapshots for offline correlation.
 */
public final class ValinorSparkSampler {
    private static final long STARTUP_GRACE_MS = 2500L;
    private static final long SAMPLE_INTERVAL_MS = 100L;
    private static final double SLOW_FRAME_MS = 40.0;
    private static final double SLOW_TICK_MS = 10.0;
    private static final double HITCH_ELAPSED_MS = 40.0;
    private static final double SEVERE_SNAPSHOT_MS = 50.0;
    private static final int MAX_HITCH_SNAPSHOTS = 32;

    private static final Object LOCK = new Object();
    private static volatile boolean running = false;
    private static Thread samplerThread = null;
    private static File outFile = null;

    private static final class ModBucket {
        int total = 0;
        int baseline = 0;
        int hitch = 0;
        final Map<String, Integer> methods = new HashMap<>();
        final Map<String, Integer> phases = new HashMap<>();
    }

    private static final class MethodBucket {
        final String method;
        final String mod;
        int total = 0;
        int baseline = 0;
        int hitch = 0;
        MethodBucket(String method, String mod) {
            this.method = method;
            this.mod = mod;
        }
    }

    private static final class ChainBucket {
        final String chain;
        final String mod;
        int total = 0;
        int hitch = 0;
        ChainBucket(String chain, String mod) {
            this.chain = chain;
            this.mod = mod;
        }
    }

    private static final class PhaseBucket {
        int total = 0;
        int hitch = 0;
    }

    private static final class HitchSnapshot {
        final double tsMonoS;
        final long frameSeq;
        final double elapsedMs;
        final String phase;
        final String mod;
        final String state;
        final List<String> frames;
        HitchSnapshot(double tsMonoS, long frameSeq, double elapsedMs, String phase, String mod, String state, List<String> frames) {
            this.tsMonoS = tsMonoS;
            this.frameSeq = frameSeq;
            this.elapsedMs = elapsedMs;
            this.phase = phase;
            this.mod = mod;
            this.state = state;
            this.frames = frames;
        }
    }

    // Sampler-owned state (written only by samplerThread while running, read after join)
    private static int totalSamples = 0;
    private static int rawHandshakes = 0;
    private static int baselineSamples = 0;
    private static int hitchSamples = 0;
    private static int nativeGlSamples = 0;
    private static int javaParkSamples = 0;
    private static int javaCpuSamples = 0;
    private static long tickCounter = 0L;
    private static final Map<String, ModBucket> modBuckets = new HashMap<>();
    private static final Map<String, MethodBucket> methodBuckets = new HashMap<>();
    private static final Map<String, ChainBucket> chainBuckets = new HashMap<>();
    private static final Map<String, PhaseBucket> phaseBuckets = new HashMap<>();
    private static final class PhaseDetail {
        int total = 0;
        final Map<String, Integer> mods = new HashMap<>();
        final Map<String, MethodBucket> methods = new HashMap<>();
    }
    private static final int MAX_PHASE_METHODS = 160;
    private static final Map<String, PhaseDetail> phaseDetails = new HashMap<>();
    private static final PhaseDetail tickSpikeDetail = new PhaseDetail();
    private static final Map<String, ChainBucket> tickSpikeChains = new HashMap<>();
    private static final List<HitchSnapshot> hitchSnapshots = new ArrayList<>();

    private ValinorSparkSampler() {}

    public static void start(Thread renderThread, File sparkOutFile) {
        if (renderThread == null || sparkOutFile == null) return;
        synchronized (LOCK) {
            if (running) return;
            outFile = sparkOutFile;
            resetStats();
            running = true;
            samplerThread = new Thread(() -> runLoop(renderThread), "Valinor-Spark-Sampler");
            samplerThread.setDaemon(true);
            samplerThread.setPriority(Thread.MIN_PRIORITY);
            samplerThread.start();
        }
    }

    public static void stopAndFlush() {
        Thread t;
        File f;
        synchronized (LOCK) {
            if (!running && samplerThread == null) return;
            running = false;
            t = samplerThread;
            f = outFile;
            samplerThread = null;
        }
        if (t != null) {
            t.interrupt();
            try {
                t.join(250L);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        }
        if (f != null) {
            writeJson(f);
        }
    }

    private static void resetStats() {
        totalSamples = 0;
        rawHandshakes = 0;
        baselineSamples = 0;
        hitchSamples = 0;
        nativeGlSamples = 0;
        javaParkSamples = 0;
        javaCpuSamples = 0;
        tickCounter = 0L;
        modBuckets.clear();
        methodBuckets.clear();
        chainBuckets.clear();
        phaseBuckets.clear();
        phaseDetails.clear();
        tickSpikeDetail.total = 0;
        tickSpikeDetail.mods.clear();
        tickSpikeDetail.methods.clear();
        tickSpikeChains.clear();
        hitchSnapshots.clear();
    }

    private static void runLoop(Thread target) {
        try {
            Thread.sleep(STARTUP_GRACE_MS);
        } catch (InterruptedException e) {
            if (!running) return;
        }
        while (running && ProbeRecorder.isActive()) {
            try {
                Thread.sleep(SAMPLE_INTERVAL_MS);
            } catch (InterruptedException e) {
                if (!running) break;
            }
            if (!running || !ProbeRecorder.isActive()) break;
            try {
                sampleOnce(target);
            } catch (Throwable ignored) {
            }
        }
    }

    private static void sampleOnce(Thread target) {
        long nowNs = System.nanoTime();
        long frameStartNs = ProbeRecorder.getCurrentFrameStartNs();
        long phaseStartNs = ProbeRecorder.getCurrentPhaseStartNs();
        long frameSeq = ProbeRecorder.getCurrentFrameSeq();
        String phase = ProbeRecorder.getCurrentPhase();
        if (phase == null || phase.isEmpty()) phase = "idle";

        double elapsedMs = (frameStartNs > 0L && nowNs >= frameStartNs)
            ? (nowNs - frameStartNs) / 1_000_000.0
            : 0.0;
        double phaseElapsedMs = (phaseStartNs > 0L && nowNs >= phaseStartNs)
            ? (nowNs - phaseStartNs) / 1_000_000.0
            : 0.0;
        boolean isSlowTick = "tick".equals(phase) && phaseElapsedMs >= SLOW_TICK_MS;

        if ("idle".equals(phase) && elapsedMs < 25.0) {
            return;
        }

        tickCounter++;
        // Adaptive cadence: sample fast baseline frames every 300ms (3x weight), slow frames or slow ticks every 100ms
        boolean fastFrame = elapsedMs < SLOW_FRAME_MS && !isSlowTick;
        if (fastFrame && (tickCounter % 3L) != 0L) {
            return;
        }
        int weight = fastFrame ? 3 : 1;

        StackTraceElement[] stack = target.getStackTrace();
        if (stack == null || stack.length == 0) return;
        rawHandshakes++;

        boolean isHitch = elapsedMs >= HITCH_ELAPSED_MS;

        totalSamples += weight;
        if (isHitch) hitchSamples += weight;
        else baselineSamples += weight;

        // Classify top-of-stack state
        String topClass = stack[0].getClassName();
        String topMethod = stack[0].getMethodName();
        String state = classifyState(topClass, topMethod);
        if ("native_gl_wait".equals(state)) nativeGlSamples += weight;
        else if ("java_park_wait".equals(state)) javaParkSamples += weight;
        else javaCpuSamples += weight;

        // Attribute to first meaningful mod/subsystem frame from top down,
        // and build a compact 3-frame caller chain (leaf <- mid <- attributed_mod)
        String attributedMod = "minecraft_vanilla";
        String attributedMethod = shortName(topClass) + "." + topMethod;
        boolean foundMod = false;
        boolean foundAnyApp = false;
        List<String> chainParts = new ArrayList<>(3);

        for (int i = 0; i < stack.length && i < 48; i++) {
            StackTraceElement el = stack[i];
            String cls = el.getClassName();
            if (isInternalOverhead(cls)) continue;
            String mName = el.getMethodName();
            String label = shortName(cls) + "." + mName;
            String mod = mapClassAndMethodToMod(cls, mName);
            if (chainParts.size() < 2 && mod != null && !"jdk_runtime".equals(mod)) {
                if (chainParts.isEmpty() || !chainParts.get(chainParts.size() - 1).equals(label)) {
                    chainParts.add(label);
                }
            }
            if (!foundAnyApp && mod != null) {
                attributedMethod = label;
                attributedMod = mod;
                foundAnyApp = true;
            }
            if (mod != null && !"minecraft_vanilla".equals(mod) && !"opengl_lwjgl".equals(mod) && !"jdk_runtime".equals(mod)) {
                attributedMod = mod;
                attributedMethod = label;
                if (chainParts.isEmpty() || !chainParts.get(chainParts.size() - 1).equals(label)) {
                    if (chainParts.size() < 3) chainParts.add(label);
                    else chainParts.set(2, label);
                }
                foundMod = true;
                break;
            }
        }
        if (!foundMod && !foundAnyApp) {
            attributedMod = "opengl_lwjgl".equals(mapClassToMod(topClass)) ? "opengl_lwjgl" : "jdk_runtime";
        }

        // Update mod bucket
        ModBucket mb = modBuckets.computeIfAbsent(attributedMod, k -> new ModBucket());
        mb.total += weight;
        if (isHitch) mb.hitch += weight;
        else mb.baseline += weight;
        mb.methods.merge(attributedMethod, weight, Integer::sum);
        mb.phases.merge(phase, weight, Integer::sum);

        // Update method bucket
        final String finalMethod = attributedMethod;
        final String finalMod = attributedMod;
        String mKey = finalMod + "|" + finalMethod;
        MethodBucket methB = methodBuckets.computeIfAbsent(mKey, k -> new MethodBucket(finalMethod, finalMod));
        methB.total += weight;
        if (isHitch) methB.hitch += weight;
        else methB.baseline += weight;

        // Update caller-chain bucket (reveals mod callers behind vanilla/LWJGL helpers)
        if (!chainParts.isEmpty()) {
            String chainStr = String.join(" <- ", chainParts);
            String cKey = finalMod + "|" + chainStr;
            ChainBucket cb = chainBuckets.computeIfAbsent(cKey, k -> new ChainBucket(chainStr, finalMod));
            cb.total += weight;
            if (isHitch) cb.hitch += weight;
        }

        // Update phase bucket
        PhaseBucket pb = phaseBuckets.computeIfAbsent(phase, k -> new PhaseBucket());
        pb.total += weight;
        if (isHitch) pb.hitch += weight;

        PhaseDetail pd = phaseDetails.computeIfAbsent(phase, k -> new PhaseDetail());
        pd.total += weight;
        pd.mods.merge(finalMod, weight, Integer::sum);
        MethodBucket pmb = pd.methods.get(mKey);
        if (pmb == null && pd.methods.size() < MAX_PHASE_METHODS) {
            pmb = new MethodBucket(finalMethod, finalMod);
            pd.methods.put(mKey, pmb);
        }
        if (pmb != null) {
            pmb.total += weight;
            if (isHitch) pmb.hitch += weight;
            else pmb.baseline += weight;
        }

        if (isSlowTick) {
            tickSpikeDetail.total += weight;
            tickSpikeDetail.mods.merge(finalMod, weight, Integer::sum);
            MethodBucket tmb = tickSpikeDetail.methods.get(mKey);
            if (tmb == null && tickSpikeDetail.methods.size() < MAX_PHASE_METHODS) {
                tmb = new MethodBucket(finalMethod, finalMod);
                tickSpikeDetail.methods.put(mKey, tmb);
            }
            if (tmb != null) {
                tmb.total += weight;
                if (isHitch) tmb.hitch += weight;
                else tmb.baseline += weight;
            }
            if (!chainParts.isEmpty()) {
                String tChainStr = String.join(" <- ", chainParts);
                String tcKey = finalMod + "|" + tChainStr;
                ChainBucket tcb = tickSpikeChains.computeIfAbsent(tcKey, k -> new ChainBucket(tChainStr, finalMod));
                tcb.total += weight;
                if (isHitch) tcb.hitch += weight;
            }
        }

        // Record severe hitch stack snapshots (keep top MAX_HITCH_SNAPSHOTS by elapsedMs, deduping same frameSeq)
        if (elapsedMs >= SEVERE_SNAPSHOT_MS) {
            List<String> frames = new ArrayList<>(14);
            for (int i = 0; i < stack.length && frames.size() < 14; i++) {
                String c = stack[i].getClassName();
                if (isInternalOverhead(c)) continue;
                frames.add(shortName(c) + "." + stack[i].getMethodName());
            }
            HitchSnapshot snap = new HitchSnapshot(
                Math.round((nowNs / 1_000_000_000.0) * 1000.0) / 1000.0,
                frameSeq,
                Math.round(elapsedMs * 10.0) / 10.0,
                phase,
                attributedMod,
                state,
                frames
            );
            // If we already captured an earlier snapshot for this exact frameSeq, keep the deeper (higher elapsedMs) one
            int existingIdx = -1;
            if (frameSeq > 0L) {
                for (int i = 0; i < hitchSnapshots.size(); i++) {
                    if (hitchSnapshots.get(i).frameSeq == frameSeq) {
                        existingIdx = i;
                        break;
                    }
                }
            }
            if (existingIdx >= 0) {
                if (snap.elapsedMs > hitchSnapshots.get(existingIdx).elapsedMs) {
                    hitchSnapshots.set(existingIdx, snap);
                }
            } else if (hitchSnapshots.size() < MAX_HITCH_SNAPSHOTS) {
                hitchSnapshots.add(snap);
            } else {
                int minIdx = 0;
                for (int i = 1; i < hitchSnapshots.size(); i++) {
                    if (hitchSnapshots.get(i).elapsedMs < hitchSnapshots.get(minIdx).elapsedMs) {
                        minIdx = i;
                    }
                }
                if (snap.elapsedMs > hitchSnapshots.get(minIdx).elapsedMs) {
                    hitchSnapshots.set(minIdx, snap);
                }
            }
        }
    }

    private static boolean isInternalOverhead(String cls) {
        return cls.startsWith("dev.valinor.probe.")
            || cls.startsWith("org.spongepowered.asm.")
            || cls.startsWith("net.fabricmc.loader.")
            || cls.startsWith("org.quiltmc.loader.")
            || cls.startsWith("cpw.mods.")
            || cls.startsWith("org.prismlauncher.")
            || cls.startsWith("org.multimc.")
            || cls.startsWith("com.atlauncher.")
            || cls.startsWith("net.minecraft.client.main.")
            || cls.startsWith("com.llamalad7.mixinextras.")
            || cls.startsWith("jdk.internal.");
    }

    private static String mapClassAndMethodToMod(String cls, String methodName) {
        // Detect Fabric Mixin injected methods inside vanilla classes (e.g., handler$fge000$paramax$paceBeforeSwap or paramax$preciseWait)
        if ((cls.startsWith("net.minecraft.") || cls.startsWith("com.mojang.")) && methodName != null && methodName.indexOf('$') > 0) {
            String[] parts = methodName.split("\\$");
            if (parts.length >= 4 && (parts[0].equals("handler") || parts[0].equals("redirect") || parts[0].equals("modifyArg")
                    || parts[0].equals("modifyArgs") || parts[0].equals("modifyConstant") || parts[0].equals("modifyVariable")
                    || parts[0].equals("wrapOperation") || parts[0].equals("wrapWithCondition") || parts[0].equals("modifyExpressionValue"))) {
                String modId = parts[2];
                if (!modId.isEmpty() && !modId.equals("valinor_probe") && !modId.equals("valinor")) {
                    return modId;
                }
            } else if (parts.length >= 2 && parts[0].length() >= 3 && Character.isLowerCase(parts[0].charAt(0))
                    && !parts[0].equals("lambda") && !parts[0].equals("method") && !parts[0].equals("valinor")) {
                return parts[0];
            }
        }
        return mapClassToMod(cls);
    }

    private static String classifyState(String cls, String method) {
        if (cls.startsWith("org.lwjgl.")) {
            if (method.contains("PollEvents") || method.contains("SwapBuffers")
                || method.contains("ClientWaitSync") || method.contains("Finish")
                || method.contains("Wait") || method.contains("Flush")
                || method.equals("invokeV") || method.equals("invokePV")) {
                return "native_gl_wait";
            }
        }
        if ((cls.startsWith("java.util.concurrent.locks.LockSupport") && method.contains("park"))
            || (cls.equals("java.lang.Object") && method.equals("wait"))
            || (cls.equals("java.lang.Thread") && method.equals("sleep"))) {
            return "java_park_wait";
        }
        return "java_cpu";
    }

    public static String mapClassToMod(String cls) {
        if (cls.startsWith("java.") || cls.startsWith("javax.") || cls.startsWith("sun.") || cls.startsWith("jdk.")) {
            return "jdk_runtime";
        }
        if (cls.startsWith("org.lwjgl.")) return "opengl_lwjgl";
        if (cls.startsWith("net.minecraft.") || cls.startsWith("com.mojang.")) return "minecraft_vanilla";
        if (cls.startsWith("net.irisshaders.")) return "iris";
        if (cls.startsWith("net.caffeinemc.mods.sodium.") || cls.startsWith("me.jellysquid.mods.sodium.")) return "sodium";
        if (cls.startsWith("net.caffeinemc.mods.lithium.") || cls.startsWith("me.jellysquid.mods.lithium.")) return "lithium";
        if (cls.startsWith("com.seibel.distanthorizons.")) return "distanthorizons";
        if (cls.startsWith("io.homo.superresolution.") || cls.startsWith("io.homo.irisapi.")) return "super_resolution";
        if (cls.startsWith("pigcart.particlerain.")) return "particlerain";
        if (cls.startsWith("org.orecruncher.dsurround.") || cls.startsWith("org.orecruncher.sndctrl.")) return "dynamicsurroundings";
        if (cls.startsWith("me.lortseam.atmosfera.") || cls.contains(".atmosfera.")) return "atmosfera";
        if (cls.startsWith("traben.entity_model_features.")) return "entity_model_features";
        if (cls.startsWith("traben.entity_texture_features.")) return "entity_texture_features";
        if (cls.startsWith("foundationgames.enhancedblockentities.")) return "enhancedblockentities";
        if (cls.startsWith("net.raphimc.immediatelyfast.")) return "immediatelyfast";
        if (cls.startsWith("dev.rilith.swinginglanterns.")) return "swinginglanterns";
        if (cls.startsWith("io.github.lucaargolo.seasons.")) return "fabric_seasons";
        if (cls.startsWith("com.ishland.c2me.")) return "c2me";
        if (cls.startsWith("com.ishland.vmp.")) return "vmp";
        if (cls.startsWith("org.embeddedt.modernfix.")) return "modernfix";
        if (cls.startsWith("malte0811.ferritecore.")) return "ferritecore";
        if (cls.startsWith("com.sonicether.soundphysics.") || cls.contains("soundphysics")) return "sound_physics";
        if (cls.startsWith("eu.ha3.presencefootsteps.")) return "presencefootsteps";
        if (cls.startsWith("randommcsomethin.fallingleaves.")) return "fallingleaves";
        if (cls.startsWith("dev.lambdaurora.lambdynlights.")) return "lambdynlights";
        if (cls.startsWith("net.diebuddies.physics.")) return "physicsmod";
        if (cls.startsWith("xaero.")) return "xaero_map";
        if (cls.startsWith("journeymap.")) return "journeymap";
        if (cls.startsWith("com.goby56.wakes.")) return "wakes";
        if (cls.startsWith("com.iafenvoy.visuality.") || cls.startsWith("visuality.")) return "visuality";
        if (cls.startsWith("com.github.exopandora.") || cls.contains(".underlay.")) return "underlay";
        if (cls.startsWith("me.shedaniel.rei.")) return "rei";
        if (cls.startsWith("dev.emi.emi.")) return "emi";
        if (cls.startsWith("mezz.jei.")) return "jei";
        if (cls.startsWith("net.fabricmc.fabric.")) return "fabric_api";
        if (cls.startsWith("it.unimi.dsi.fastutil.") || cls.startsWith("com.google.") || cls.startsWith("org.joml.") || cls.startsWith("io.netty.")) {
            return null; // library utility; walk further down stack to find caller mod
        }
        String[] parts = cls.split("\\.");
        if (parts.length >= 3) {
            return "mod:" + parts[0] + "." + parts[1] + "." + parts[2];
        } else if (parts.length >= 2) {
            return "mod:" + parts[0] + "." + parts[1];
        }
        return "mod:" + cls;
    }

    private static String shortName(String cls) {
        int idx = cls.lastIndexOf('.');
        if (idx <= 0) return cls;
        int prev = cls.lastIndexOf('.', idx - 1);
        return (prev > 0) ? cls.substring(prev + 1) : cls;
    }

    private static String esc(String s) {
        if (s == null) return "";
        StringBuilder sb = new StringBuilder(s.length() + 8);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"' -> sb.append("\\\"");
                case '\\' -> sb.append("\\\\");
                case '\n' -> sb.append("\\n");
                case '\r' -> sb.append("\\r");
                case '\t' -> sb.append("\\t");
                default -> {
                    if (c < 0x20) sb.append(' ');
                    else sb.append(c);
                }
            }
        }
        return sb.toString();
    }

    private static double pct(int part, int whole) {
        if (whole <= 0) return 0.0;
        return Math.round((part * 1000.0) / whole) / 10.0;
    }

    private static void writeJson(File file) {
        try (BufferedWriter w = new BufferedWriter(
                new OutputStreamWriter(new FileOutputStream(file, false), StandardCharsets.UTF_8), 32768)) {
            StringBuilder sb = new StringBuilder(12288);
            sb.append("{\n");
            sb.append("  \"sample_interval_ms\": ").append(SAMPLE_INTERVAL_MS).append(",\n");
            sb.append("  \"adaptive_baseline_interval_ms\": ").append(SAMPLE_INTERVAL_MS * 3L).append(",\n");
            sb.append("  \"raw_handshakes\": ").append(rawHandshakes).append(",\n");
            sb.append("  \"hitch_threshold_ms\": ").append(HITCH_ELAPSED_MS).append(",\n");
            sb.append("  \"total_samples\": ").append(totalSamples).append(",\n");
            sb.append("  \"baseline_samples\": ").append(baselineSamples).append(",\n");
            sb.append("  \"hitch_samples\": ").append(hitchSamples).append(",\n");
            sb.append("  \"state_breakdown\": {\n");
            sb.append("    \"native_gl_wait\": ").append(nativeGlSamples).append(",\n");
            sb.append("    \"java_park_wait\": ").append(javaParkSamples).append(",\n");
            sb.append("    \"java_cpu\": ").append(javaCpuSamples).append("\n");
            sb.append("  },\n");

            // Phase breakdown
            sb.append("  \"phase_samples\": {\n");
            List<Map.Entry<String, PhaseBucket>> pEntries = new ArrayList<>(phaseBuckets.entrySet());
            pEntries.sort((a, b) -> Integer.compare(b.getValue().total, a.getValue().total));
            for (int i = 0; i < pEntries.size(); i++) {
                Map.Entry<String, PhaseBucket> e = pEntries.get(i);
                PhaseBucket pb = e.getValue();
                sb.append("    \"").append(esc(e.getKey())).append("\": {")
                  .append("\"total\": ").append(pb.total)
                  .append(", \"pct\": ").append(pct(pb.total, totalSamples))
                  .append(", \"hitch\": ").append(pb.hitch)
                  .append(", \"hitch_pct\": ").append(pct(pb.hitch, hitchSamples))
                  .append("}").append(i + 1 < pEntries.size() ? ",\n" : "\n");
            }
            sb.append("  },\n");

            // Mod hotspots
            sb.append("  \"mod_hotspots\": [\n");
            List<Map.Entry<String, ModBucket>> mEntries = new ArrayList<>(modBuckets.entrySet());
            mEntries.sort((a, b) -> Integer.compare(b.getValue().total, a.getValue().total));
            int modLimit = Math.min(20, mEntries.size());
            for (int i = 0; i < modLimit; i++) {
                Map.Entry<String, ModBucket> e = mEntries.get(i);
                ModBucket mb = e.getValue();
                double basePct = pct(mb.baseline, baselineSamples);
                double hitchPct = pct(mb.hitch, hitchSamples);
                double enrich = (basePct > 0.1) ? Math.round((hitchPct / basePct) * 100.0) / 100.0 : (hitchPct > 0.0 ? 10.0 : 0.0);

                List<Map.Entry<String, Integer>> topM = new ArrayList<>(mb.methods.entrySet());
                topM.sort((a, b) -> Integer.compare(b.getValue(), a.getValue()));

                String domPhase = "unknown";
                int domPhaseCount = -1;
                for (Map.Entry<String, Integer> pe : mb.phases.entrySet()) {
                    if (pe.getValue() > domPhaseCount) {
                        domPhaseCount = pe.getValue();
                        domPhase = pe.getKey();
                    }
                }

                sb.append("    {")
                  .append("\"mod\": \"").append(esc(e.getKey())).append("\", ")
                  .append("\"total\": ").append(mb.total).append(", ")
                  .append("\"total_pct\": ").append(pct(mb.total, totalSamples)).append(", ")
                  .append("\"baseline\": ").append(mb.baseline).append(", ")
                  .append("\"baseline_pct\": ").append(basePct).append(", ")
                  .append("\"hitch\": ").append(mb.hitch).append(", ")
                  .append("\"hitch_pct\": ").append(hitchPct).append(", ")
                  .append("\"hitch_enrichment\": ").append(enrich).append(", ")
                  .append("\"dominant_phase\": \"").append(esc(domPhase)).append("\", ")
                  .append("\"top_methods\": [");
                int mLim = Math.min(5, topM.size());
                for (int j = 0; j < mLim; j++) {
                    sb.append("{\"method\": \"").append(esc(topM.get(j).getKey()))
                      .append("\", \"count\": ").append(topM.get(j).getValue()).append("}");
                    if (j + 1 < mLim) sb.append(", ");
                }
                sb.append("]}").append(i + 1 < modLimit ? ",\n" : "\n");
            }
            sb.append("  ],\n");

            // Top hot methods globally
            sb.append("  \"top_methods\": [\n");
            List<MethodBucket> methList = new ArrayList<>(methodBuckets.values());
            methList.sort((a, b) -> Integer.compare(b.total, a.total));
            int methLim = Math.min(25, methList.size());
            for (int i = 0; i < methLim; i++) {
                MethodBucket mb = methList.get(i);
                sb.append("    {")
                  .append("\"method\": \"").append(esc(mb.method)).append("\", ")
                  .append("\"mod\": \"").append(esc(mb.mod)).append("\", ")
                  .append("\"total\": ").append(mb.total).append(", ")
                  .append("\"total_pct\": ").append(pct(mb.total, totalSamples)).append(", ")
                  .append("\"baseline\": ").append(mb.baseline).append(", ")
                  .append("\"hitch\": ").append(mb.hitch)
                  .append("}").append(i + 1 < methLim ? ",\n" : "\n");
            }
            sb.append("  ],\n");

            // Top 3-frame caller chains (reveals mod callers behind vanilla/LWJGL helpers)
            sb.append("  \"caller_chains\": [\n");
            List<ChainBucket> chainList = new ArrayList<>(chainBuckets.values());
            chainList.sort((a, b) -> Integer.compare(b.total, a.total));
            int chainLim = Math.min(20, chainList.size());
            for (int i = 0; i < chainLim; i++) {
                ChainBucket cb = chainList.get(i);
                sb.append("    {")
                  .append("\"chain\": \"").append(esc(cb.chain)).append("\", ")
                  .append("\"mod\": \"").append(esc(cb.mod)).append("\", ")
                  .append("\"total\": ").append(cb.total).append(", ")
                  .append("\"total_pct\": ").append(pct(cb.total, totalSamples)).append(", ")
                  .append("\"hitch\": ").append(cb.hitch)
                  .append("}").append(i + 1 < chainLim ? ",\n" : "\n");
            }
            sb.append("  ],\n");

            // Worst hitch stack snapshots (frame-seq tagged for exact per-hitch joining)
            sb.append("  \"hitch_snapshots\": [\n");
            hitchSnapshots.sort(Comparator.comparingDouble((HitchSnapshot s) -> s.elapsedMs).reversed());
            for (int i = 0; i < hitchSnapshots.size(); i++) {
                HitchSnapshot s = hitchSnapshots.get(i);
                sb.append("    {")
                  .append("\"ts_mono_s\": ").append(s.tsMonoS).append(", ")
                  .append("\"frame\": ").append(s.frameSeq).append(", ")
                  .append("\"elapsed_ms\": ").append(s.elapsedMs).append(", ")
                  .append("\"phase\": \"").append(esc(s.phase)).append("\", ")
                  .append("\"mod\": \"").append(esc(s.mod)).append("\", ")
                  .append("\"state\": \"").append(esc(s.state)).append("\", ")
                  .append("\"frames\": [");
                for (int j = 0; j < s.frames.size(); j++) {
                    sb.append("\"").append(esc(s.frames.get(j))).append("\"");
                    if (j + 1 < s.frames.size()) sb.append(", ");
                }
                sb.append("]}").append(i + 1 < hitchSnapshots.size() ? ",\n" : "\n");
            }
            sb.append("  ],\n");

            // Per-phase hotspots: which mods/methods the Render thread was inside for each frame phase
            sb.append("  \"phase_hotspots\": {\n");
            List<Map.Entry<String, PhaseDetail>> pdEntries = new ArrayList<>(phaseDetails.entrySet());
            pdEntries.sort((a, b) -> Integer.compare(b.getValue().total, a.getValue().total));
            int pdLim = Math.min(16, pdEntries.size());
            for (int i = 0; i < pdLim; i++) {
                Map.Entry<String, PhaseDetail> pe = pdEntries.get(i);
                sb.append("    \"").append(esc(pe.getKey())).append("\": ");
                appendPhaseDetail(sb, pe.getValue());
                sb.append(i + 1 < pdLim ? ",\n" : "\n");
            }
            sb.append("  },\n");

            // Backwards-compatible HUD-only view (derived from the generic per-phase data)
            PhaseDetail hudPd = phaseDetails.get("hud");
            sb.append("  \"hud_hotspots\": ");
            appendPhaseDetail(sb, hudPd != null ? hudPd : new PhaseDetail());
            sb.append(",\n");

            // Slow-tick hotspots (>= SLOW_TICK_MS) for granular tick spike attribution
            sb.append("  \"tick_spike_hotspots\": ");
            appendTickSpikeDetail(sb, tickSpikeDetail, tickSpikeChains);
            sb.append("\n}\n");
            w.write(sb.toString());
            w.flush();
        } catch (Throwable ignored) {
        }
    }

    private static void appendPhaseDetail(StringBuilder sb, PhaseDetail pd) {
        sb.append("{\"total_samples\": ").append(pd.total).append(", \"mods\": [");
        List<Map.Entry<String, Integer>> modList = new ArrayList<>(pd.mods.entrySet());
        modList.sort((a, b) -> Integer.compare(b.getValue(), a.getValue()));
        int mLim = Math.min(6, modList.size());
        for (int i = 0; i < mLim; i++) {
            Map.Entry<String, Integer> me = modList.get(i);
            sb.append("{\"mod\": \"").append(esc(me.getKey()))
              .append("\", \"samples\": ").append(me.getValue())
              .append(", \"pct\": ").append(pct(me.getValue(), pd.total)).append("}");
            if (i + 1 < mLim) sb.append(", ");
        }
        sb.append("], \"methods\": [");
        List<MethodBucket> methList = new ArrayList<>(pd.methods.values());
        methList.sort((a, b) -> Integer.compare(b.total, a.total));
        int hLim = Math.min(8, methList.size());
        for (int i = 0; i < hLim; i++) {
            MethodBucket mb = methList.get(i);
            sb.append("{\"method\": \"").append(esc(mb.method))
              .append("\", \"mod\": \"").append(esc(mb.mod))
              .append("\", \"total\": ").append(mb.total)
              .append(", \"pct\": ").append(pct(mb.total, pd.total))
              .append(", \"hitch\": ").append(mb.hitch).append("}");
            if (i + 1 < hLim) sb.append(", ");
        }
        sb.append("]}");
    }

    private static void appendTickSpikeDetail(StringBuilder sb, PhaseDetail pd, Map<String, ChainBucket> chains) {
        sb.append("{\"threshold_ms\": ").append(SLOW_TICK_MS).append(", \"total_samples\": ").append(pd.total).append(", \"mods\": [");
        List<Map.Entry<String, Integer>> modList = new ArrayList<>(pd.mods.entrySet());
        modList.sort((a, b) -> Integer.compare(b.getValue(), a.getValue()));
        int mLim = Math.min(6, modList.size());
        for (int i = 0; i < mLim; i++) {
            Map.Entry<String, Integer> me = modList.get(i);
            sb.append("{\"mod\": \"").append(esc(me.getKey()))
              .append("\", \"samples\": ").append(me.getValue())
              .append(", \"pct\": ").append(pct(me.getValue(), pd.total)).append("}");
            if (i + 1 < mLim) sb.append(", ");
        }
        sb.append("], \"methods\": [");
        List<MethodBucket> methList = new ArrayList<>(pd.methods.values());
        methList.sort((a, b) -> Integer.compare(b.total, a.total));
        int hLim = Math.min(8, methList.size());
        for (int i = 0; i < hLim; i++) {
            MethodBucket mb = methList.get(i);
            sb.append("{\"method\": \"").append(esc(mb.method))
              .append("\", \"mod\": \"").append(esc(mb.mod))
              .append("\", \"total\": ").append(mb.total)
              .append(", \"pct\": ").append(pct(mb.total, pd.total))
              .append(", \"hitch\": ").append(mb.hitch).append("}");
            if (i + 1 < hLim) sb.append(", ");
        }
        sb.append("], \"caller_chains\": [");
        List<ChainBucket> chainList = new ArrayList<>(chains.values());
        chainList.sort((a, b) -> Integer.compare(b.total, a.total));
        int cLim = Math.min(8, chainList.size());
        for (int i = 0; i < cLim; i++) {
            ChainBucket cb = chainList.get(i);
            sb.append("{\"chain\": \"").append(esc(cb.chain))
              .append("\", \"mod\": \"").append(esc(cb.mod))
              .append("\", \"total\": ").append(cb.total)
              .append(", \"pct\": ").append(pct(cb.total, pd.total)).append("}");
            if (i + 1 < cLim) sb.append(", ");
        }
        sb.append("]}");
    }
}
