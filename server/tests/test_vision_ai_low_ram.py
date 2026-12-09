"""Unit tests for sequential Vision AI model unloading under SUNSYNC_VISION_LOW_RAM."""

from __future__ import annotations

import numpy as np
from app.schemas.vision_ai import (
    CameraIntrinsicsInput,
    MarkerAnchorInput,
    VisionFurnitureEstimateRequest,
)

from engine.vision_ai.pipeline import VisionRegistrationPipeline
from engine.vision_ai.protocols import (
    CompositeDepthEstimator,
    CompositeFurnitureDetector,
    DetectedObject2D,
    MonocularDepthAdapter,
    YoloV8DetectorAdapter,
)


def _identity_T() -> list[float]:
    return [
        1.0,
        0.0,
        0.0,
        1.5,
        0.0,
        0.0,
        1.0,
        0.0,
        0.0,
        -1.0,
        0.0,
        1.5,
        0.0,
        0.0,
        0.0,
        1.0,
    ]


class _SpyDetector:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def detect(self, image_rgb: np.ndarray | None, hints=None) -> list[DetectedObject2D]:
        self.events.append("detect")
        return [
            DetectedObject2D(
                box_xyxy=(220.0, 140.0, 420.0, 320.0),
                label="desk",
                confidence=0.92,
                raw_class_name="dining table",
            )
        ]

    def unload(self) -> None:
        self.events.append("unload_detector")


class _SpyDepth:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def estimate_relative_depth(
        self, image_rgb: np.ndarray | None, width: int, height: int
    ) -> np.ndarray:
        self.events.append("depth")
        return np.full((height, width), 2.0, dtype=np.float32)

    def unload(self) -> None:
        self.events.append("unload_depth")


def _make_request() -> VisionFurnitureEstimateRequest:
    import base64
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (640, 480), color=(128, 128, 128)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return VisionFurnitureEstimateRequest(
        image_base64=b64,
        camera=CameraIntrinsicsInput(
            width=640,
            height=480,
            fx=500.0,
            fy=500.0,
            cx=320.0,
            cy=240.0,
        ),
        marker_anchor=MarkerAnchorInput(
            code_id=0,
            side_length_m=0.6,
            corners_px=[(280.0, 180.0), (360.0, 180.0), (360.0, 260.0), (280.0, 260.0)],
        ),
        T_ENU_camera=_identity_T(),
    )


def test_adapters_unload_clear_cached_models() -> None:
    events: list[str] = []
    det_comp = CompositeFurnitureDetector(primary_detector=_SpyDetector(events), mode="auto")
    depth_comp = CompositeDepthEstimator(primary=_SpyDepth(events), mode="auto")
    det_comp.unload()
    depth_comp.unload()
    assert events == ["unload_detector", "unload_depth"]

    yolo = YoloV8DetectorAdapter(model_path="nonexistent.pt")
    yolo._model = object()
    yolo.unload()
    assert yolo._model is None

    depth = MonocularDepthAdapter(model_name="dummy")
    depth._pipe = object()
    depth.unload()
    assert depth._pipe is None


def test_low_ram_mode_unloads_detector_before_depth(monkeypatch) -> None:
    events: list[str] = []
    pipeline = VisionRegistrationPipeline(
        detector=CompositeFurnitureDetector(primary_detector=_SpyDetector(events), mode="auto"),
        depth_estimator=CompositeDepthEstimator(primary=_SpyDepth(events), mode="auto"),
    )
    img = np.zeros((480, 640, 3), dtype=np.uint8)

    monkeypatch.delenv("SUNSYNC_VISION_LOW_RAM", raising=False)
    pipeline.run(
        scene_id="s1",
        room_id="r1",
        room_floor_vertices=[(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)],
        room_height_m=2.5,
        T_ENU_marker=[
            1.0,
            0.0,
            0.0,
            2.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            1.5,
            0.0,
            0.0,
            0.0,
            1.0,
        ],
        request=_make_request(),
        observation_id="obs_1",
        image_rgb=img,
    )
    assert events == ["detect", "depth"]

    events.clear()
    monkeypatch.setenv("SUNSYNC_VISION_LOW_RAM", "1")
    pipeline.run(
        scene_id="s1",
        room_id="r1",
        room_floor_vertices=[(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)],
        room_height_m=2.5,
        T_ENU_marker=[
            1.0,
            0.0,
            0.0,
            2.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            1.5,
            0.0,
            0.0,
            0.0,
            1.0,
        ],
        request=_make_request(),
        observation_id="obs_2",
        image_rgb=img,
    )
    assert events == ["detect", "unload_detector", "depth", "unload_depth"]
