"""Shared missing-aware standardization for ML train, runtime, and export."""
import numpy as np


def standardize(arr: np.ndarray, mean, std) -> np.ndarray:
    """Standardize array and fill NaN/±inf with 0 (training mean in z-space)."""
    return np.nan_to_num(
        (arr - mean) / np.where(std > 1e-10, std, 1.0), nan=0.0, posinf=0.0, neginf=0.0
    )
