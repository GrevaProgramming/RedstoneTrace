package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "com.seibel.distanthorizons.core.render.renderer.LodRenderer", remap = false)
public abstract class DistantHorizonsLodMixin {
    @Inject(method = "render", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onDhRenderStart(CallbackInfo ci) {
        ProbeRecorder.onDhStart();
    }

    @Inject(method = "render", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onDhRenderEnd(CallbackInfo ci) {
        ProbeRecorder.onDhEnd();
    }

    @Inject(method = "renderDeferred", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onDhDeferredStart(CallbackInfo ci) {
        ProbeRecorder.onDhStart();
    }

    @Inject(method = "renderDeferred", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onDhDeferredEnd(CallbackInfo ci) {
        ProbeRecorder.onDhEnd();
    }
}
