"""Static output dimension limits for the native GPU project exporter."""


def supports_native_gpu_dimensions(width: int, height: int) -> bool:
    """Only even output dimensions up to 4K pixel area (landscape or portrait)."""
    return (
        64 <= width <= 3840
        and 64 <= height <= 3840
        and width * height <= 3840 * 2160
        and width % 2 == 0
        and height % 2 == 0
    )
