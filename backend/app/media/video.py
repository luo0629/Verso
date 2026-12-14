"""Decode bounded generated MP4 in the existing isolated parser process."""

from app.media.execution import MediaContentError
from app.media.mp4 import open_mp4


def picture_changed(first: bytes, current: bytes) -> bool:
    """Ignore small codec fluctuations in 64 × 64 RGB thumbnails."""
    return sum(abs(a - b) >= 12 for a, b in zip(first, current, strict=True)) >= 48


def inspect_video(data: bytes, *, check_picture: bool = False) -> dict:
    import av

    with open_mp4(data) as container:
        if not isinstance(container, av.container.InputContainer):
            raise ValueError("Input container required")
        if len(container.streams.video) != 1 or len(container.streams) > 2:
            raise ValueError("Exactly one video and optional audio stream are required")
        stream = container.streams.video[0]
        rate = float(stream.average_rate or 0)
        width, height = stream.codec_context.width, stream.codec_context.height
        if not 0 < rate <= 120 or not 0 < width * height <= 8_294_400 or max(width, height) > 4096:
            raise ValueError("Unsupported video dimensions or rate")
        codec = stream.codec_context.name
        if codec not in {"h264", "hevc", "av1", "mpeg4"}:
            raise MediaContentError("MEDIA_UNSUPPORTED", "Unsupported video codec")
        for item in container.streams:
            item.codec_context.thread_count = 1
            if item.type not in {"audio", "video"}:
                raise ValueError("Unsupported extra stream")
        if container.duration is None or not 0 < container.duration <= 30_000_000:
            raise ValueError("Unsupported video duration")
        frames, samples, end_time, previous_time = 0, 0, 0.0, -1.0
        has_detail = moving = False
        first_pixels = None
        for frame in container.decode():
            if isinstance(frame, av.VideoFrame):
                frames += 1
                timestamp = frame.time
                if (
                    (frame.width, frame.height) != (width, height)
                    or frames > 3600
                    or frames / rate > 30
                    or timestamp is None
                    or not 0 <= timestamp <= 30 - 1 / rate
                    or timestamp < previous_time
                ):
                    raise ValueError("Video exceeds decoding limits")
                # Inspect the entire decode until a visible picture and change have been seen.
                # Blank opening or closing frames alone are valid fades.
                if check_picture and not (has_detail and moving):
                    from PIL import ImageStat

                    with frame.to_image(width=64, height=64, threads=1) as sample:
                        has_detail = has_detail or max(ImageStat.Stat(sample).stddev) >= 2.0
                        pixels = sample.tobytes()
                    if first_pixels is None:
                        first_pixels = pixels
                    elif not moving:
                        moving = picture_changed(first_pixels, pixels)
                previous_time = timestamp
                end_time = max(end_time, timestamp + 1 / rate)
            else:
                if (
                    not isinstance(frame, av.AudioFrame)
                    or not 8000 <= frame.sample_rate <= 48000
                    or len(frame.layout.channels) > 2
                ):
                    raise ValueError("Unsupported audio stream")
                samples += frame.samples
                if samples > 48000 * 30:
                    raise ValueError("Audio exceeds decoding limits")
        if check_picture and not (has_detail and moving):
            raise ValueError("Shot video lacks a visible moving picture")
        if not frames:
            raise ValueError("No decoded video")
    return {
        "media_type": "video/mp4",
        "width": width,
        "height": height,
        "duration_ms": round(end_time * 1000),
        "frame_rate": rate,
        "codec": codec,
        "decoded_frames": frames,
        "has_audio": bool(samples),
        "full_decode_verified": True,
    }
