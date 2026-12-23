package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "com.mojang.blaze3d.systems.RenderSystem", remap = false)
public abstract class RenderSystemMixin {
    @Inject(method = "flipFrame", at = @At("HEAD"), remap = false, require = 0)
    private static void valinor$onSwapStart(long window, CallbackInfo ci) {
        ProbeRecorder.onSwapStart();
    }

    @Inject(method = "flipFrame", at = @At("RETURN"), remap = false, require = 0)
    private static void valinor$onSwapEnd(long window, CallbackInfo ci) {
        ProbeRecorder.onSwapEnd();
    }
}
