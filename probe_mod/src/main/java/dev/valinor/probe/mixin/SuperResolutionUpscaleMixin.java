package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import io.homo.superresolution.api.AbstractAlgorithm;
import io.homo.superresolution.common.SuperResolution;
import io.homo.superresolution.common.minecraft.handler.RenderHandlerManager;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "io.homo.superresolution.shadercompat.IrisShaderCompatUpscaleDispatcher", remap = false)
public abstract class SuperResolutionUpscaleMixin {
    @Unique
    private static int valinor$lastRenderW = -1;
    @Unique
    private static int valinor$lastRenderH = -1;
    @Unique
    private static int valinor$lastScreenW = -1;
    @Unique
    private static int valinor$lastScreenH = -1;

    @Inject(method = "dispatchUpscale", at = @At("HEAD"), remap = false, require = 0)
    private static void valinor$onSrUpscaleStart(CallbackInfo ci) {
        ProbeRecorder.onSrUpscaleStart();
        int sw = RenderHandlerManager.getScreenWidth();
        int sh = RenderHandlerManager.getScreenHeight();
        int rw = RenderHandlerManager.getRenderWidth();
        int rh = RenderHandlerManager.getRenderHeight();
        if (valinor$lastRenderW > 0 && (rw != valinor$lastRenderW || rh != valinor$lastRenderH || sw != valinor$lastScreenW || sh != valinor$lastScreenH)) {
            try {
                AbstractAlgorithm algo = SuperResolution.getCurrentAlgorithm();
                if (algo != null) {
                    algo.resize(sw, sh);
                }
            } catch (Throwable ignored) {
            }
        }
        valinor$lastScreenW = sw;
        valinor$lastScreenH = sh;
        valinor$lastRenderW = rw;
        valinor$lastRenderH = rh;
    }

    @Inject(method = "dispatchUpscale", at = @At("RETURN"), remap = false, require = 0)
    private static void valinor$onSrUpscaleEnd(CallbackInfo ci) {
        ProbeRecorder.onSrUpscaleEnd();
    }
}
