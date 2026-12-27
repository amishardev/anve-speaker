import sys, numpy as np, torch
z = {}
for i, f in enumerate(sys.argv[2:]): z.update({f"{i}/{k}": v.numpy() for k, v in torch.load(f).items()})
np.savez(sys.argv[1], count=len(sys.argv) - 2, **z); print(sys.argv[1], len(sys.argv) - 2, "nets")
