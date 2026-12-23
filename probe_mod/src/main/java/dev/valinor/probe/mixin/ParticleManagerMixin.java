package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.minecraft.class_702", remap = false)
public abstract class ParticleManagerMixin {
    @Inject(method = "method_3049", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onParticlesStart(CallbackInfo ci) {
        ProbeRecorder.onParticlesStart();
    }

    @Inject(method = "method_3049", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onParticlesEnd(CallbackInfo ci) {
        ProbeRecorder.onParticlesEnd();
    }
}
