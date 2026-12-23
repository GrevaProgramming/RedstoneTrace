package dev.valinor.probe.mixin;

import dev.valinor.probe.ProbeRecorder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.Redirect;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Pseudo
@Mixin(targets = "net.minecraft.class_757", remap = false)
public abstract class GameRendererMixin {
    @Inject(method = "method_3192", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onGameRenderStart(CallbackInfo ci) {
        ProbeRecorder.onGameRenderStart();
    }

    @Inject(method = "method_3192", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onGameRenderEnd(CallbackInfo ci) {
        ProbeRecorder.onGameRenderEnd();
    }

    @Inject(method = "method_3188", at = @At("HEAD"), remap = false, require = 0)
    private void valinor$onWorldStart(CallbackInfo ci) {
        ProbeRecorder.onRenderWorldStart();
    }

    @Inject(method = "method_3188", at = @At("RETURN"), remap = false, require = 0)
    private void valinor$onWorldEnd(CallbackInfo ci) {
        ProbeRecorder.onRenderWorldEnd();
    }

    @Redirect(
            method = "method_3192",
            at = @At(
                    value = "INVOKE",
                    target = "Lnet/minecraft/class_329;method_1753(Lnet/minecraft/class_332;Lnet/minecraft/class_9779;)V"
            ),
            remap = false,
            require = 0
    )
    private void valinor$wrapHudRender(
            net.minecraft.class_329 hud,
            net.minecraft.class_332 context,
            net.minecraft.class_9779 tickCounter) {
        ProbeRecorder.onHudStart();
        try {
            hud.method_1753(context, tickCounter);
        } finally {
            ProbeRecorder.onHudEnd();
        }
    }

    @Redirect(
            method = "method_3192",
            at = @At(
                    value = "INVOKE",
                    target = "Lnet/minecraft/class_4071;method_25394(Lnet/minecraft/class_332;IIF)V"
            ),
            remap = false,
            require = 0
    )
    private void valinor$wrapOverlayRender(
            net.minecraft.class_4071 overlay,
            net.minecraft.class_332 context,
            int mouseX,
            int mouseY,
            float delta) {
        ProbeRecorder.onScreenStart();
        try {
            overlay.method_25394(context, mouseX, mouseY, delta);
        } finally {
            ProbeRecorder.onScreenEnd();
        }
    }

    @Redirect(
            method = "method_3192",
            at = @At(
                    value = "INVOKE",
                    target = "Lnet/minecraft/class_437;method_47413(Lnet/minecraft/class_332;IIF)V"
            ),
            remap = false,
            require = 0
    )
    private void valinor$wrapScreenRender(
            net.minecraft.class_437 screen,
            net.minecraft.class_332 context,
            int mouseX,
            int mouseY,
            float delta) {
        ProbeRecorder.onScreenStart();
        try {
            screen.method_47413(context, mouseX, mouseY, delta);
        } finally {
            ProbeRecorder.onScreenEnd();
        }
    }
}
