package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.irisshaders.iris.pipeline.CompositeRenderer", remap = false)
public abstract class IrisCompositeMixin {
    @Inject(method = "renderAll", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onCompositeStart(CallbackInfo ci) {
        ProbeRecorder.onCompositeStart();
    }

    @Inject(method = "renderAll", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onCompositeEnd(CallbackInfo ci) {
        ProbeRecorder.onCompositeEnd();
    }
}
