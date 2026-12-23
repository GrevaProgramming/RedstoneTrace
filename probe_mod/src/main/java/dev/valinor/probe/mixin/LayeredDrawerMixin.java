package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Redirect;

@Pseudo
@Mixin(targets = "net.minecraft.class_9080", remap = false)
public abstract class LayeredDrawerMixin {
    @Redirect(
            method = "method_55813",
            at = @At(
                    value = "INVOKE",
                    target = "Lnet/minecraft/class_9080$class_9081;render(Lnet/minecraft/class_332;Lnet/minecraft/class_9779;)V"
            ),
            remap = false,
            require = 0
    )
    private void valinor$wrapHudLayer(
            net.minecraft.class_9080.class_9081 layer,
            net.minecraft.class_332 context,
            net.minecraft.class_9779 tickCounter) {
        if (!ProbeRecorder.isActive()) {
            layer.render(context, tickCounter);
            return;
        }
        String clsName = layer.getClass().getName();
        if (clsName.startsWith("net.minecraft.class_9080")) {
            layer.render(context, tickCounter);
            return;
        }
        long t0 = System.nanoTime();
        try {
            layer.render(context, tickCounter);
        } finally {
            ProbeRecorder.recordHudLayer(layer, System.nanoTime() - t0);
        }
    }
}
