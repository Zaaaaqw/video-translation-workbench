from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


AGENT_REACH_MCP_ROOT = Path(
    r"external/social-post-extractor-mcp"
).resolve()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Transcribe a locally served video with Agent Reach Bailian ASR."
    )
    parser.add_argument("--video-id", required=True)
    parser.add_argument("--media-url", required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    sys.path.insert(0, str(AGENT_REACH_MCP_ROOT))
    from social_post_extractor_mcp.env_loader import load_default_env_files

    load_default_env_files(AGENT_REACH_MCP_ROOT)

    from social_post_extractor_mcp.social_extractor import (
        DashScopeASRProvider,
        ExtractionContext,
        SocialPost,
    )

    post = SocialPost(
        platform="douyin",
        content_type="video",
        source_url=args.media_url,
        resolved_url=args.media_url,
        page_url=args.media_url,
        post_id=str(args.video_id),
        title=f"douyin_{args.video_id}",
        duration_sec=max(1, round(args.duration)),
        video_url=args.media_url,
    )
    context = ExtractionContext(asr_provider="bailian")
    transcript = DashScopeASRProvider().transcribe(post, context).strip()
    if not transcript:
        raise RuntimeError("Agent Reach Bailian ASR returned empty text")

    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(transcript + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "complete",
                "video_id": str(args.video_id),
                "model": context.asr_model,
                "characters": len(transcript),
                "output": str(output),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
