"""Fixed child entry point. Install limits before reading untrusted bytes."""

import json
import sys

from app.media.execution import FAILURES, MediaContentError, MediaExecutionError, command_for
from app.media.isolation import IsolationUnavailable, seal_process
from app.media.limits import CPU_SECONDS, GENERATED_PROBE_SECONDS, restrict_process
from app.media.text import InvalidStoryText, decode_story


def read_input(limit: int | None) -> bytes:
    data = sys.stdin.buffer.read(-1 if limit is None else limit + 1)
    if not data or (limit is not None and len(data) > limit):
        raise ValueError("Invalid input size")
    return data


def main() -> None:
    operation, argument = sys.argv[1:]
    command = command_for(operation, argument)
    if operation == "inspect":
        # Domain schemas are outside Landlock's media-only runtime. Load the
        # fixed implementation before sealing, while input is still unread.
        from app.media.render_inspection import inspect_render

    if operation == "lip-sync":
        from app.media.lip_sync import encode_lip_sync

    cpu_seconds: int | None
    if operation in {"generated-probe", "shot-probe", "shot-tail-probe"}:
        cpu_seconds = GENERATED_PROBE_SECONDS[argument.partition("/")[0]]
    elif operation in {"render", "inspect"}:
        cpu_seconds = None
    elif operation == "lip-sync":
        cpu_seconds = 120
    else:
        cpu_seconds = CPU_SECONDS
    try:
        restrict_process(cpu_seconds=cpu_seconds)
    except OSError:
        raise MediaExecutionError("SANDBOX_UNAVAILABLE") from None
    seal_process()
    if operation == "render":
        from app.media.timeline_encoder import encode_timeline

        # Only the encoder owns the serialized plan, so it can free it after parsing.
        result = encode_timeline(read_input(command.input_limit))
    else:
        data = read_input(command.input_limit)
        if operation == "story":
            result = decode_story(data, argument)
        elif operation == "preview":
            from app.media.render_process import render

            result = render(data, argument)
        elif operation == "inspect":
            result = inspect_render(data).model_dump_json().encode()
        elif operation in {"shot-probe", "shot-tail-probe"}:
            from app.media.video import inspect_video

            result = json.dumps(
                inspect_video(
                    data, check_picture=True, capture_tail=operation == "shot-tail-probe"
                ),
                separators=(",", ":"),
            ).encode()
        elif operation == "sample":
            from app.media.video_frames import sample_video

            result = sample_video(data)
        elif operation == "lip-sync":
            result = encode_lip_sync(data)
        else:
            from app.media.probe import inspect_media

            result = json.dumps(inspect_media(data, argument), separators=(",", ":")).encode()
    if not result or (command.output_limit is not None and len(result) > command.output_limit):
        raise ValueError("Invalid output size")
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    try:
        main()
    except MemoryError:
        sys.stderr.write("VERSO_MEDIA:MEMORY_LIMIT\n")
        raise SystemExit(1) from None
    except IsolationUnavailable:
        sys.stderr.write("VERSO_MEDIA:SANDBOX_UNAVAILABLE\n")
        raise SystemExit(1) from None
    except InvalidStoryText as exc:
        sys.stderr.write("VERSO_MEDIA:" + exc.reason + "\n")
        raise SystemExit(1) from None
    except (MediaContentError, MediaExecutionError) as exc:
        reason = exc.reason if exc.reason in FAILURES else "INVALID_MEDIA"
        sys.stderr.write("VERSO_MEDIA:" + reason + "\n")
        raise SystemExit(1) from None
    except Exception:
        sys.stderr.write("VERSO_MEDIA:INVALID_MEDIA\n")
        raise SystemExit(1) from None
