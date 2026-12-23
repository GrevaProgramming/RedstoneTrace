package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "io.homo.superresolution.shadercompat.IrisShaderCompatUpscaleDispatcher", remap = false)
public abstract class SuperResolutionUpscaleMixin {
    @Inject(method = "dispatchUpscale", at = @At("HEAD"), remap = false, require = 0)
    private static void valinor$onSrUpscaleStart(CallbackInfo ci) {
        ProbeRecorder.onSrUpscaleStart();
    }

    @Inject(method = "dispatchUpscale", at = @At("RETURN"), remap = false, require = 0)
    private static void valinor$onSrUpscaleEnd(CallbackInfo ci) {
        ProbeRecorder.onSrUpscaleEnd();
    }
}
