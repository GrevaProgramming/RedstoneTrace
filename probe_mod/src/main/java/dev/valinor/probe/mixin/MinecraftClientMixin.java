package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.minecraft.class_310", remap = false)
public abstract class MinecraftClientMixin {
    @Inject(method = "method_1574", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onTickStart(CallbackInfo ci) {
        ProbeRecorder.onTickStart();
    }

    @Inject(method = "method_1574", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onTickEnd(CallbackInfo ci) {
        ProbeRecorder.onTickEnd();
    }

    @Inject(method = "method_1523", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onFrameStart(boolean tick, CallbackInfo ci) {
        ProbeRecorder.onFrameStart();
    }

    @Inject(method = "method_1523", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onFrameEnd(boolean tick, CallbackInfo ci) {
        ProbeRecorder.onFrameEnd(this);
    }
}
