"""Generate the synthetic DICOM fixtures used by the DICOM stack tests.

Creates ``dicom_cine/`` next to this script:

- ``dicom_cine/cine/``  — classic per-file series: 3 slices x 4 phases of
  16x16 pixels, SeriesDescription "SA cine stack".
- ``dicom_cine/scout/`` — a single-file "Scout" series, so series listing
  and cine auto-detection have something to reject.
- ``dicom_cine/multiframe/`` — one enhanced multi-frame file holding the
  same 3x4 grid in a single object, with per-frame geometry in
  PerFrameFunctionalGroupsSequence and a rescale transform (slope 0.5,
  intercept -10) in SharedFunctionalGroupsSequence.  Frames are written
  phase-major (all slices of phase 0, then phase 1, ...) so readers must
  regroup by position rather than rely on file order.

Pixel values are display values 0-255 (stored values for the multi-frame
file are back-computed through the rescale).  With the written
WindowCenter=127.5 / WindowWidth=255 the display->PNG mapping is the
identity, so tests can assert exact pixel values.  Pixel (row=0, col=0)
carries a marker value encoding (slice, phase); see ``marker_value``.

Run:  python make_dicom_fixture.py
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

ROWS = 16
COLS = 16
N_SLICES = 3
N_PHASES = 4
SLICE_GAP = 8.0  # mm along the stack normal (z)
PIXEL_SPACING = [2.0, 2.0]

STUDY_UID = "1.2.826.0.1.3680043.8.498.10000000000000000000000000000001"
CINE_SERIES_UID = "1.2.826.0.1.3680043.8.498.10000000000000000000000000000002"
SCOUT_SERIES_UID = "1.2.826.0.1.3680043.8.498.10000000000000000000000000000003"
MF_SERIES_UID = "1.2.826.0.1.3680043.8.498.10000000000000000000000000000004"

MR_IMAGE_STORAGE = "1.2.840.10008.5.1.4.1.1.4"
ENHANCED_MR_IMAGE_STORAGE = "1.2.840.10008.5.1.4.1.1.4.1"


def marker_value(slice_idx: int, phase_idx: int) -> int:
    """Display value stored at pixel (0, 0) for a given slice/phase."""
    return 100 + slice_idx * 30 + phase_idx * 5


def frame_pixels(slice_idx: int, phase_idx: int) -> np.ndarray:
    """Deterministic, asymmetric 16x16 display-value frame (0-255)."""
    r = np.arange(ROWS)[:, None]
    c = np.arange(COLS)[None, :]
    pix = (r * 2 + c).astype(np.uint16)  # max 44, asymmetric in row/col
    pix[0, 0] = marker_value(slice_idx, phase_idx)
    return pix


def _base_dataset(sop_class_uid: str) -> FileDataset:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class_uid
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\x00" * 128)
    ds.SOPClassUID = sop_class_uid
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = STUDY_UID
    ds.PatientName = "Fixture^Cine"
    ds.PatientID = "FIXTURE001"
    ds.Modality = "MR"
    ds.StudyDate = "20260101"
    ds.StudyTime = "000000"

    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.Rows = ROWS
    ds.Columns = COLS
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    return ds


def write_classic_series(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    instance = 1
    for slice_idx in range(N_SLICES):
        for phase_idx in range(N_PHASES):
            ds = _base_dataset(MR_IMAGE_STORAGE)
            ds.SeriesInstanceUID = CINE_SERIES_UID
            ds.SeriesNumber = 5
            ds.SeriesDescription = "SA cine stack"
            ds.InstanceNumber = instance
            ds.ImagePositionPatient = [0.0, 0.0, slice_idx * SLICE_GAP]
            ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
            ds.PixelSpacing = PIXEL_SPACING
            ds.TriggerTime = phase_idx * 50.0
            ds.WindowCenter = 127.5
            ds.WindowWidth = 255.0
            ds.RescaleSlope = 1.0
            ds.RescaleIntercept = 0.0
            ds.PixelData = frame_pixels(slice_idx, phase_idx).tobytes()
            ds.save_as(
                out_dir / f"cine_s{slice_idx}_p{phase_idx}.dcm",
                write_like_original=False,
            )
            instance += 1


def write_scout_series(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ds = _base_dataset(MR_IMAGE_STORAGE)
    ds.SeriesInstanceUID = SCOUT_SERIES_UID
    ds.SeriesNumber = 1
    ds.SeriesDescription = "Scout"
    ds.InstanceNumber = 1
    ds.ImagePositionPatient = [0.0, 0.0, -50.0]
    ds.ImageOrientationPatient = [1, 0, 0, 0, 0, -1]
    ds.PixelSpacing = PIXEL_SPACING
    ds.WindowCenter = 127.5
    ds.WindowWidth = 255.0
    ds.PixelData = frame_pixels(0, 0).tobytes()
    ds.save_as(out_dir / "scout_0.dcm", write_like_original=False)


# Intercept must be <= 0 so back-computed stored values stay non-negative
# (display values start at 0 and stored values are unsigned).
MF_RESCALE_SLOPE = 0.5
MF_RESCALE_INTERCEPT = -10.0


def write_multiframe(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ds = _base_dataset(ENHANCED_MR_IMAGE_STORAGE)
    ds.SeriesInstanceUID = MF_SERIES_UID
    ds.SeriesNumber = 6
    ds.SeriesDescription = "SA cine stack multiframe"
    ds.InstanceNumber = 1
    ds.NumberOfFrames = N_SLICES * N_PHASES
    ds.WindowCenter = 127.5
    ds.WindowWidth = 255.0

    # Shared functional groups: pixel measures + rescale
    shared = Dataset()
    pms = Dataset()
    pms.PixelSpacing = PIXEL_SPACING
    pms.SliceThickness = SLICE_GAP
    shared.PixelMeasuresSequence = [pms]
    pvt = Dataset()
    pvt.RescaleSlope = MF_RESCALE_SLOPE
    pvt.RescaleIntercept = MF_RESCALE_INTERCEPT
    shared.PixelValueTransformationSequence = [pvt]
    orient = Dataset()
    orient.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    shared.PlaneOrientationSequence = [orient]
    ds.SharedFunctionalGroupsSequence = [shared]

    # Per-frame groups, phase-major so frames are NOT slice-contiguous
    per_frame = []
    stored_frames = []
    for phase_idx in range(N_PHASES):
        for slice_idx in range(N_SLICES):
            fg = Dataset()
            pos = Dataset()
            pos.ImagePositionPatient = [0.0, 0.0, slice_idx * SLICE_GAP]
            fg.PlanePositionSequence = [pos]
            fc = Dataset()
            fc.TemporalPositionIndex = phase_idx + 1
            fc.DimensionIndexValues = [phase_idx + 1, slice_idx + 1]
            fg.FrameContentSequence = [fc]
            per_frame.append(fg)

            display = frame_pixels(slice_idx, phase_idx).astype(np.float64)
            stored = (display - MF_RESCALE_INTERCEPT) / MF_RESCALE_SLOPE
            stored_frames.append(np.round(stored).astype(np.uint16))
    ds.PerFrameFunctionalGroupsSequence = per_frame
    ds.PixelData = np.stack(stored_frames).tobytes()
    ds.save_as(out_dir / "multiframe.dcm", write_like_original=False)


def main() -> None:
    root = Path(__file__).parent / "dicom_cine"
    write_classic_series(root / "cine")
    write_scout_series(root / "scout")
    write_multiframe(root / "multiframe")
    n = sum(1 for _ in root.rglob("*.dcm"))
    print(f"Wrote {n} DICOM files under {root}")


if __name__ == "__main__":
    main()
