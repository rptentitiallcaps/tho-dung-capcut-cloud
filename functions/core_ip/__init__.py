# -*- coding: utf-8 -*-
"""Core IP package for Thợ Dựng — CapCut Cloud Brain (Firebase Functions Python 3.11)."""

from .cloud_solver import (
    CLOUD_COLOR_PRESETS,
    PUBLIC_PRESET_CATALOG,
    solve_cloud_autograde_batch,
    solve_cloud_cut_plan,
)
from .license_crypto import (
    DEFAULT_CLAIM_VAULT_SECRET,
    compute_hw_binding_seal,
    decrypt_claim_key,
    encrypt_claim_key,
    generate_random_license_key,
    hash_license_key,
    is_valid_sha256_hex,
    mask_license_key,
    normalize_license_key,
    verify_hw_binding_seal,
)

__all__ = [
    "CLOUD_COLOR_PRESETS",
    "DEFAULT_CLAIM_VAULT_SECRET",
    "PUBLIC_PRESET_CATALOG",
    "compute_hw_binding_seal",
    "decrypt_claim_key",
    "encrypt_claim_key",
    "generate_random_license_key",
    "hash_license_key",
    "is_valid_sha256_hex",
    "mask_license_key",
    "normalize_license_key",
    "solve_cloud_autograde_batch",
    "solve_cloud_cut_plan",
    "verify_hw_binding_seal",
]
