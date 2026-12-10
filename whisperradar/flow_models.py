"""Which Flow image model a job asks for. Pure, so it can be tested without Flow.

Both reference images and production images default to Nano Banana 3, sent explicitly
on every job so Flow's project default cannot drift to another model.

The names are what Flow's model menu shows; FlowBatch matches them exactly (a trailing
version number is allowed, so "Nano Banana 3" also matches "Nano Banana 3.1") and stops
with the menu's contents when a name is not there, never picking another model.
"""
DEFAULT = "Nano Banana 3"


def ref_model(cfg=None) -> str:
    """Flow model for reference images (config.yaml `studio.flow_ref_model`, else Nano Banana 3)."""
    return (str(getattr(cfg, "flow_ref_model", "") or "").strip()
            or str(getattr(cfg, "flow_image_model", "") or "").strip()
            or DEFAULT)


def image_model(cfg=None) -> str:
    """Flow model for production images (config.yaml `studio.flow_image_model`, else Nano Banana 3)."""
    return (str(getattr(cfg, "flow_image_model", "") or "").strip()
            or str(getattr(cfg, "flow_image_model_v3", "") or "").strip()
            or DEFAULT)
