package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.irisshaders.iris.shadows.ShadowRenderer", remap = false)
public abstract class IrisShadowMixin {
    @Inject(method = "renderShadows", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onShadowStart(CallbackInfo ci) {
        ProbeRecorder.onShadowStart();
    }

    @Inject(method = "renderShadows", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onShadowEnd(CallbackInfo ci) {
        ProbeRecorder.onShadowEnd();
    }
}
