"""Enroll and compare a room owner's face on the Raspberry Pi."""

import argparse
import tempfile
from dataclasses import dataclass
from pathlib import Path


MODELS_DIR = Path(__file__).resolve().parent / "models"
OWNER_PROFILE = Path.home() / ".local" / "share" / "group11" / "owner_faces.npy"
DEFAULT_THRESHOLD = 0.65


class FaceImageError(ValueError):
    """A photo does not contain one usable face."""


@dataclass(frozen=True)
class FaceMatch:
    status: str
    threshold: float
    score: float | None = None
    reason: str = ""

    def __str__(self) -> str:
        if self.score is None:
            return f"result={self.status} reason={self.reason}"
        return f"result={self.status} score={self.score:.3f} threshold={self.threshold:.3f}"


@dataclass(frozen=True)
class FaceBox:
    """One face in a frame, for the live preview overlay."""
    x: int
    y: int
    w: int
    h: int
    det_score: float                 # YuNet: how sure this is a face
    similarity: float | None = None  # SFace: how close to the owner (None = not compared)


class FaceModels:
    def __init__(self, models_dir: Path) -> None:
        import cv2

        version = tuple(map(int, cv2.__version__.split(".")[:2]))
        if version < (4, 8):
            raise RuntimeError(f"YuNet 2023mar requires OpenCV 4.8 or newer. Found {cv2.__version__}.")

        self.cv2 = cv2
        self.detector = cv2.FaceDetectorYN.create(
            str(models_dir / "yunet.onnx"), "", (320, 320), score_threshold=0.80
        )
        self.recognizer = cv2.FaceRecognizerSF.create(str(models_dir / "sface.onnx"), "")

    def feature(self, path: Path):
        image = self.cv2.imread(str(path))
        if image is None:
            raise FaceImageError("unreadable_photo")

        height, width = image.shape[:2]
        if max(height, width) > 640:
            scale = 640 / max(height, width)
            image = self.cv2.resize(
                image, (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=self.cv2.INTER_AREA,
            )
        self.detector.setInputSize((image.shape[1], image.shape[0]))
        _, faces = self.detector.detect(image)
        if faces is None or len(faces) == 0:
            raise FaceImageError("no_face")
        if len(faces) != 1:
            raise FaceImageError("multiple_faces")

        aligned = self.recognizer.alignCrop(image, faces[0])
        return self.recognizer.feature(aligned).copy()

    def detect_rows(self, image, detect_width: int = 320):
        """YuNet rows for every face, in the coordinates of `image` (detected on a smaller copy)."""
        height, width = image.shape[:2]
        scale = min(1.0, detect_width / width)
        small = image
        if scale < 1.0:
            small = self.cv2.resize(
                image, (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=self.cv2.INTER_AREA,
            )
        self.detector.setInputSize((small.shape[1], small.shape[0]))
        _, faces = self.detector.detect(small)
        if faces is None or len(faces) == 0:
            return []
        rows = faces.copy()
        rows[:, :14] /= scale  # box and landmarks back to full size; column 14 is the score
        return list(rows)

    def similarity(self, image, row, references) -> float:
        """Best SFace cosine score between one detected face and the owner profile."""
        aligned = self.recognizer.alignCrop(image, row)
        query = self.recognizer.feature(aligned)
        return float(max(
            self.recognizer.match(query, reference.reshape(1, -1), self.cv2.FaceRecognizerSF_FR_COSINE)
            for reference in references
        ))

    def identify(self, path: Path, references, threshold: float) -> FaceMatch:
        try:
            query = self.feature(path)
        except FaceImageError as exc:
            return FaceMatch("unknown", threshold, reason=str(exc))

        score = max(
            self.recognizer.match(query, reference.reshape(1, -1), self.cv2.FaceRecognizerSF_FR_COSINE)
            for reference in references
        )
        status = "owner" if score >= threshold else "visitor"
        return FaceMatch(status, threshold, score)


def enroll(models: FaceModels, photos: list[Path], profile: Path) -> None:
    import numpy as np

    features = []
    for photo in photos:
        try:
            features.append(models.feature(photo).reshape(-1))
        except FaceImageError as exc:
            raise FaceImageError(f"{photo}: {exc}") from exc

    profile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=profile.parent, suffix=".npy", delete=False) as handle:
        pending = Path(handle.name)
    try:
        np.save(pending, np.stack(features), allow_pickle=False)
        pending.replace(profile)
    finally:
        pending.unlink(missing_ok=True)
    print(f"enrolled={len(features)} profile={profile}")


def load_profile(path: Path):
    import numpy as np

    with path.open("rb") as handle:
        references = np.load(handle, allow_pickle=False)
    if (
        not isinstance(references, np.ndarray)
        or references.ndim != 2
        or references.shape[0] == 0
        or references.shape[1] != 128
        or references.dtype != np.float32
        or not np.isfinite(references).all()
    ):
        raise ValueError(f"Invalid owner profile: {path}")
    return references


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-dir", type=Path, default=MODELS_DIR)
    parser.add_argument("--profile", type=Path, default=OWNER_PROFILE)
    subcommands = parser.add_subparsers(dest="command", required=True)
    enrollment = subcommands.add_parser("enroll", help="Create or replace the owner profile")
    enrollment.add_argument("photos", type=Path, nargs="+")
    identification = subcommands.add_parser("identify", help="Compare new photos with the owner profile")
    identification.add_argument("photos", type=Path, nargs="+")
    identification.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    args = parser.parse_args()

    if args.command == "identify" and not 0 < args.threshold <= 1:
        parser.error("--threshold must be between 0 (exclusive) and 1 (inclusive)")

    import cv2

    try:
        models = FaceModels(args.models_dir)
        if args.command == "enroll":
            enroll(models, args.photos, args.profile)
            return

        references = load_profile(args.profile)
        for photo in args.photos:
            print(f"{models.identify(photo, references, args.threshold)} photo={photo}")
    except (OSError, RuntimeError, ValueError, cv2.error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
