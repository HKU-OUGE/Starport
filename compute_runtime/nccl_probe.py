"""Single-node acceptance job. Run inside the isolated job, one rank per GPU."""

from datetime import timedelta
import json
import os
from pathlib import Path


def probe():
    import torch
    import torch.distributed as dist

    rank = int(os.environ["RANK"])
    local_rank = int(os.environ["LOCAL_RANK"])
    world = int(os.environ["WORLD_SIZE"])
    if world < 2 or not torch.cuda.is_available():
        raise RuntimeError("distributed_cuda_required")
    torch.cuda.set_device(local_rank)
    tensor = torch.ones((128, 128), device="cuda")
    if (tensor @ tensor)[0, 0].item() != 128:
        raise RuntimeError("cuda_matmul_failed")

    dist.init_process_group("nccl", timeout=timedelta(seconds=90))
    try:
        total = torch.tensor([rank + 1.0], device="cuda")
        dist.all_reduce(total)
        if dist.get_backend() != "nccl" or total.item() != world * (world + 1) / 2:
            raise RuntimeError("collective_verification_failed")
        row = {"rank": rank, "world_size": world, "collective_backend": "nccl",
               "cuda_matmul": True, "distributed_sum": total.item()}
        output = Path("/output/results")
        output.mkdir(parents=True, exist_ok=True)
        (output / f"rank-{rank}.json").write_text(json.dumps(row), encoding="utf-8")
        print(json.dumps(row), flush=True)
        dist.barrier()
    finally:
        dist.destroy_process_group()


if __name__ == "__main__":
    probe()
