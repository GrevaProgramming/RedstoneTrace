package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.caffeinemc.mods.sodium.client.render.SodiumWorldRenderer", remap = false)
public abstract class SodiumTerrainMixin {
    @Inject(method = "drawChunkLayer", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onTerrainStart(CallbackInfo ci) {
        ProbeRecorder.onTerrainStart();
    }

    @Inject(method = "drawChunkLayer", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onTerrainEnd(CallbackInfo ci) {
        ProbeRecorder.onTerrainEnd();
    }
}
