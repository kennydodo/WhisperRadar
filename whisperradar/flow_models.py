"""Which Flow image model a job asks for. Pure, so it can be tested without Flow.

Both reference images and production images default to Nano Banana 2.1, sent explicitly
on every job so Flow's project default cannot drift to another model. Channels and
individual productions can switch to Nano Banana 3 (`own_channels.banana3` and
`productions.banana3`; production overrides channel, NULL inherits).

The names are what Flow's model menu shows; FlowBatch matches them exactly (a trailing
version number is allowed, so "Nano Banana 3" also matches "Nano Banana 3.1") and stops
with the menu's contents when a name is not there, never picking another model.
"""
DEFAULT = "Nano Banana 2.1"
V3 = "Nano Banana 3"


def model_names(cfg=None) -> tuple[str, str]:
    """Return (standard_model, v3_model), honouring optional config.yaml overrides."""
    std = str(getattr(cfg, "flow_image_model", "") or "").strip() or DEFAULT
    v3 = str(getattr(cfg, "flow_image_model_v3", "") or "").strip() or V3
    return std, v3


def use_v3(prod=None, channel=None) -> bool:
    """Resolve whether Nano Banana 3 is selected.

    Precedence:
      1. prod["banana3"] if set (0 -> 2.1, 1 -> 3)
      2. channel["banana3"] if set (0 -> 2.1, 1 -> 3)
      3. False (default: Nano Banana 2.1)
    """
    for row in (prod, channel):
        if row is None:
            continue
        try:
            val = row["banana3"]
        except (KeyError, IndexError, TypeError):
            val = getattr(row, "banana3", None)
        if val is not None and val != "":
            return bool(int(val))
    return False


def ref_model(cfg=None, use_newer: bool | None = None, *, prod=None, channel=None) -> str:
    """Flow model for reference images (follows Nano Banana 2.1/3 selection unless config pins `studio.flow_ref_model`)."""
    explicit = str(getattr(cfg, "flow_ref_model", "") or "").strip()
    if explicit:
        return explicit
    return image_model(cfg, use_newer=use_newer, prod=prod, channel=channel)


def image_model(cfg=None, use_newer: bool | None = None, *, prod=None, channel=None) -> str:
    """Flow model for production images (Nano Banana 2.1 by default, or Nano Banana 3 when selected)."""
    std, v3 = model_names(cfg)
    newer = use_v3(prod=prod, channel=channel) if use_newer is None else bool(use_newer)
    return v3 if newer else std
