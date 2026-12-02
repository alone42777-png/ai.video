
import os
import sys
import requests

from runwayml import RunwayML, TaskFailedError


def main():
    api_key = os.environ.get("RUNWAYML_API_SECRET")
    prompt = os.environ.get("VIDEO_PROMPT", "").strip()

    if not api_key:
        print("ERROR: Runway API key is missing.")
        sys.exit(1)

    if not prompt:
        print("ERROR: Video prompt is empty.")
        sys.exit(1)

    print("Starting Runway video generation...")

    client = RunwayML(
        api_key=api_key
    )

    try:
        task = client.text_to_video.create(
            model="seedance2_5",
            prompt_text=prompt,
            ratio="1280:720",
            duration=5,
        ).wait_for_task_output()

    except TaskFailedError as error:
        print("Runway generation failed.")
        print(error.task_details)
        sys.exit(1)

    except Exception as error:
        print(f"API error: {error}")
        sys.exit(1)

    output_urls = getattr(task, "output", None)

    if not output_urls:
        print("ERROR: Runway returned no video output.")
        print(task)
        sys.exit(1)

    video_url = output_urls[0]

    os.makedirs("output", exist_ok=True)

    output_path = "output/video.mp4"

    print("Downloading generated video...")

    try:
        response = requests.get(
            video_url,
            stream=True,
            timeout=300,
        )
        response.raise_for_status()

        with open(output_path, "wb") as video_file:
            for chunk in response.iter_content(
                chunk_size=1024 * 1024
            ):
                if chunk:
                    video_file.write(chunk)

    except Exception as error:
        print(f"Download error: {error}")
        sys.exit(1)

    print("Video generated successfully!")
    print(f"Saved to: {output_path}")


if __name__ == "__main__":
    main()
