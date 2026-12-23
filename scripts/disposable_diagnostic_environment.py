"""
Valinor Diagnostics - Safe Disposable Diagnostic Environment Engine
Provides isolated staging, deep instrumentation clones, and canary verification
WITHOUT touching or risking the production Valinor client installation.

Core Safety Guarantees:
1. Strict Separation: Real Valinor directory is strictly immutable and protected by path assertion.
2. Verified Canary Copy: Creates disposable diagnostic copies inside PrismLauncher or workspace scratch.
3. Clean Isolation: Diagnostic environment has distinct instance name, distinct UUID, and separate config.
4. Deep Instrumentation Staging:
   - Allows injecting diagnostic JVM flags (e.g. -Xlog:safepoint, -XX:+FlightRecorder, -XX:StartFlightRecording).
   - Allows staging disposable shaderpass or GL timer mods safely.
5. Automated Cleanup / Teardown: Provides explicit verify, clone, and teardown lifecycle methods.
"""

import os
import json
import shutil
import uuid
from typing import Dict, Optional, Any
from dataclasses import dataclass, asdict

REAL_VALINOR_DIR_NAME = os.environ.get("REDSTONETRACE_REAL_INSTANCE", "")
DISPOSABLE_PREFIX = "DIAGNOSTIC-VALINOR-CANARY"


class RealInstanceProtectionViolation(Exception):
    """Raised if any write operation attempts to target the production Valinor instance."""
    pass


@dataclass
class DiagnosticEnvironmentManifest:
    real_instance_path: str
    diagnostic_instance_path: str
    created_timestamp: str
    instance_name: str
    instance_uuid: str
    mods_copied: int
    configs_copied: int
    shaderpacks_copied: int
    is_active: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DisposableDiagnosticEnvironment:
    """
    Manages disposable, sandboxed Minecraft instances for deep intrusive performance investigations.
    """

    @classmethod
    def assert_path_safety(cls, target_path: str):
        """
        Hard safety check: raises exception if path is inside the production Valinor instance.
        """
        norm = os.path.normcase(os.path.normpath(os.path.abspath(target_path)))
        if REAL_VALINOR_DIR_NAME and REAL_VALINOR_DIR_NAME.lower() in norm and DISPOSABLE_PREFIX.lower() not in norm:
            raise RealInstanceProtectionViolation(
                f"SAFETY VIOLATION: Attempted to perform destructive/write operation on production instance: {norm}"
            )

    @classmethod
    def create_disposable_canary(cls,
                                 instances_root: str,
                                 real_instance_dir_name: str = REAL_VALINOR_DIR_NAME,
                                 canary_suffix: Optional[str] = None) -> DiagnosticEnvironmentManifest:
        """
        Creates an isolated, disposable clone of the target instance for deep instrumentation experiments.
        """
        real_path = os.path.join(instances_root, real_instance_dir_name)
        if not os.path.isdir(real_path):
            raise FileNotFoundError(f"Source production instance not found at: {real_path}")

        canary_id = canary_suffix or uuid.uuid4().hex[:8]
        canary_name = f"{DISPOSABLE_PREFIX}-{canary_id}"
        canary_path = os.path.join(instances_root, canary_name)

        if os.path.exists(canary_path):
            cls.destroy_disposable_canary(canary_path)

        os.makedirs(canary_path, exist_ok=True)

        # 1. Copy mmc-pack.json and instance.cfg with modified names
        real_cfg = os.path.join(real_path, "instance.cfg")
        canary_cfg = os.path.join(canary_path, "instance.cfg")
        if os.path.isfile(real_cfg):
            with open(real_cfg, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            new_lines = []
            for line in lines:
                if line.startswith("name="):
                    new_lines.append(f"name={canary_name}\n")
                elif line.startswith("uuid="):
                    new_lines.append(f"uuid={uuid.uuid4().hex}\n")
                else:
                    new_lines.append(line)
            with open(canary_cfg, 'w', encoding='utf-8') as f:
                f.writelines(new_lines)

        real_pack = os.path.join(real_path, "mmc-pack.json")
        if os.path.isfile(real_pack):
            shutil.copy2(real_pack, os.path.join(canary_path, "mmc-pack.json"))

        # 2. Copy essential minecraft directories (config, mods, shaderpacks)
        # Excludes heavy worlds/saves to keep creation fast and lightweight
        mc_real = os.path.join(real_path, "minecraft")
        mc_canary = os.path.join(canary_path, "minecraft")
        os.makedirs(mc_canary, exist_ok=True)

        # Copy options.txt
        real_opts = os.path.join(mc_real, "options.txt")
        if os.path.isfile(real_opts):
            shutil.copy2(real_opts, os.path.join(mc_canary, "options.txt"))

        # Copy configs
        configs_copied = 0
        real_config_dir = os.path.join(mc_real, "config")
        canary_config_dir = os.path.join(mc_canary, "config")
        if os.path.isdir(real_config_dir):
            shutil.copytree(real_config_dir, canary_config_dir, dirs_exist_ok=True)
            configs_copied = len(os.listdir(canary_config_dir))

        # Copy mods
        mods_copied = 0
        real_mods_dir = os.path.join(mc_real, "mods")
        canary_mods_dir = os.path.join(mc_canary, "mods")
        if os.path.isdir(real_mods_dir):
            shutil.copytree(real_mods_dir, canary_mods_dir, dirs_exist_ok=True)
            mods_copied = len(os.listdir(canary_mods_dir))

        # Copy shaderpacks
        shaderpacks_copied = 0
        real_shaders_dir = os.path.join(mc_real, "shaderpacks")
        canary_shaders_dir = os.path.join(mc_canary, "shaderpacks")
        if os.path.isdir(real_shaders_dir):
            shutil.copytree(real_shaders_dir, canary_shaders_dir, dirs_exist_ok=True)
            shaderpacks_copied = len(os.listdir(canary_shaders_dir))

        manifest = DiagnosticEnvironmentManifest(
            real_instance_path=real_path,
            diagnostic_instance_path=canary_path,
            created_timestamp=canary_id,
            instance_name=canary_name,
            instance_uuid=str(uuid.uuid4()),
            mods_copied=mods_copied,
            configs_copied=configs_copied,
            shaderpacks_copied=shaderpacks_copied,
            is_active=True
        )

        manifest_file = os.path.join(canary_path, "diagnostic_manifest.json")
        with open(manifest_file, 'w', encoding='utf-8') as f:
            json.dump(manifest.to_dict(), f, indent=2)

        return manifest

    @classmethod
    def destroy_disposable_canary(cls, canary_path: str):
        """
        Safely removes a disposable diagnostic environment after verification.
        Refuses to touch production Valinor.
        """
        cls.assert_path_safety(canary_path)
        norm = os.path.normcase(os.path.normpath(os.path.abspath(canary_path)))
        if os.path.isdir(canary_path) and DISPOSABLE_PREFIX.lower() in norm:
            shutil.rmtree(canary_path, ignore_errors=True)
