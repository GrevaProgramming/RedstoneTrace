package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.minecraft.class_761", remap = false)
public abstract class WorldRendererEntityMixin {
    @Inject(method = "method_22977", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onEntityStart(CallbackInfo ci) {
        ProbeRecorder.onEntityStart();
    }

    @Inject(method = "method_22977", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onEntityEnd(CallbackInfo ci) {
        ProbeRecorder.onEntityEnd();
    }
}
