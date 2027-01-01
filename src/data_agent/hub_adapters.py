"""Optional Hugging Face implementations of the desk's compute and storage contracts."""

from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import HTTPError
from huggingface_hub import HfApi, Volume

from .data import DataError


class HuggingFaceJobs:
    def __init__(self, token: str, namespace: str | None):
        self.api = HfApi(token=token)
        self.namespace = namespace

    def start(self, template, mounts) -> str:
        try:
            job = self.api.run_job(
                image=template.image,
                command=template.command,
                flavor=template.flavor,
                timeout=template.timeout,
                namespace=self.namespace,
                labels={"app": "data-agent-desk", "template": template.id},
                volumes=[
                    Volume(
                        type="bucket",
                        source=bucket,
                        mount_path=mount.target,
                        read_only=mount.read_only,
                    )
                    for bucket, mount in mounts
                ]
                or None,
            )
            return job.id
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError(
                "Hugging Face did not confirm submission. Check Jobs before retrying."
            ) from exc

    def status(self, remote_id: str) -> str:
        try:
            job = self.api.inspect_job(job_id=remote_id, namespace=self.namespace)
            stage = job.status.stage
            return getattr(stage, "value", stage)
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError("Hugging Face could not return the job status.") from exc

    def cancel(self, remote_id: str) -> None:
        try:
            self.api.cancel_job(job_id=remote_id, namespace=self.namespace)
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError(
                "Hugging Face did not confirm cancellation. Check the job status."
            ) from exc


class HuggingFaceBucket:
    def __init__(self, token: str, bucket: str):
        self.api = HfApi(token=token)
        self.bucket = bucket

    def put(self, key: str, data: bytes) -> None:
        try:
            self.api.batch_bucket_files(self.bucket, add=[(data, f"desk/{key}")])
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError(
                "Could not save the artifact to the configured Hugging Face bucket."
            ) from exc

    def keys(self) -> list[str]:
        try:
            items = self.api.list_bucket_tree(self.bucket, prefix="desk")
            return list(
                islice(
                    (
                        path
                        for item in items
                        if item.type == "file"
                        and (path := item.path.removeprefix("desk/")).endswith(".json")
                        and "/" not in path
                    ),
                    50,
                )
            )
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError("Could not list the configured Hugging Face bucket.") from exc

    def get(self, key: str, limit: int) -> bytes:
        try:
            with TemporaryDirectory() as scratch:
                target = Path(scratch) / "artifact.json"
                path = f"desk/{key}"
                file = next(iter(self.api.get_bucket_paths_info(self.bucket, paths=[path])), None)
                if file is None:
                    raise DataError("Artifact not found.")
                if file.size > limit:
                    raise DataError("This artifact exceeds the download limit.")
                self.api.download_bucket_files(
                    self.bucket, files=[(file, target)], raise_on_missing_files=True
                )
                with target.open("rb") as file:
                    return file.read(limit + 1)
        except DataError:
            raise
        except (OSError, ValueError, HTTPError) as exc:
            raise DataError("Could not download the artifact from the configured bucket.") from exc
