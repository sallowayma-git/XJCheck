"""Train on all families but one fold and predict the held-out fold.

``python -m tools.port_reader.train --data <dir> --folds <json> --fold 0 --seed 1 --epochs 8 --out <dir>``

Writes ``m<fold>_<seed>.pt`` and ``pred<fold>_<seed>.pkl`` (name, owner and kind probabilities, rows in the order
of the fold's project list). ``--fold all`` holds nothing out and writes only ``mall_<seed>.pt``, the weights to ship.
"""

import argparse
import pickle
import time
from collections import Counter
from pathlib import Path

import numpy as np
import torch
from torch import nn

from dwg_audit.audit.port_features import POSITION_COLUMNS

from .dataset import NOT_CANDIDATE, NOT_VISIBLE, NONE, UNLABELLED, load_arrays, read_folds, stored_indexes
from .model import PortReader, tensors

IGNORE = -100
BATCH, ROWS_PER_EPOCH, LEARNING_RATE, WEIGHT_DECAY = 512, 60000, 2e-3, .01
NAME_ERASE_RATE, TEXT_DROP_RATE, POSITION_JITTER = .15, .08, (.9, 1.1)


def targets(labels, width):
    """Name, owner and kind class of every row; ``width`` is the "none" slot.

    A true name that is not among the candidates counts as "none"; such an owner is ignored.
    """
    def classes(slots, missing):
        out = slots.copy()
        out[slots == NONE] = width
        out[(slots == NOT_CANDIDATE) | (slots == NOT_VISIBLE)] = missing
        out[slots == UNLABELLED] = IGNORE
        return out

    kind = np.where(labels[:, 2] < 0, IGNORE, labels[:, 2])
    return classes(labels[:, 0], width), classes(labels[:, 1], IGNORE), kind


def sampling_weights(arrays, name, kind):
    """Down-weight repeated symbols, up-weight the rarer kinds, skip rows without a target."""
    usable = (name != IGNORE) | (kind != IGNORE)
    keys = [(arrays["p"][row].round(1).tobytes(), arrays["f"][row, :4, :4].round(1).tobytes())
            for row in range(len(usable))]
    repeats = Counter(keys)
    weights = np.array([repeats[key] ** -.7 for key in keys]) * usable
    weights *= np.array([3. if value in (2, 3) else 1. for value in kind])
    return weights / weights.sum()


def augment(rng, features, mask, name, owner):
    """Copies of one batch with names erased, other texts dropped and positions rescaled.

    Where the true name is erased the target becomes "none": the model must refuse rather than pick another text.
    """
    features, mask, name = features.copy(), mask.copy(), name.copy()
    batch, width = mask.shape
    erased = np.where((rng.random(batch) < NAME_ERASE_RATE) & (name >= 0) & (name < width))[0]
    for row in erased:
        mask[row, name[row]] = False
        name[row] = width
    dropped = rng.random(mask.shape) < TEXT_DROP_RATE
    dropped[np.arange(batch), np.clip(name, 0, width - 1)] = False
    dropped[np.arange(batch), np.clip(owner, 0, width - 1)] = False
    mask &= ~dropped
    features[:, :, POSITION_COLUMNS] *= rng.uniform(*POSITION_JITTER, (batch, 1, 1)).astype("f4")
    return features, mask, name


def train(arrays, seed, epochs):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    name, owner, kind = targets(arrays["y"], arrays["f"].shape[1])
    weights = sampling_weights(arrays, name, kind)
    net = PortReader(arrays["f"].shape[2], arrays["p"].shape[1], arrays["n"].shape[2])
    steps = epochs * ROWS_PER_EPOCH // BATCH
    optimizer = torch.optim.AdamW(net.parameters(), LEARNING_RATE, weight_decay=WEIGHT_DECAY)
    schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, LEARNING_RATE, steps)
    loss_of = nn.CrossEntropyLoss(ignore_index=IGNORE)
    net.train()
    for _ in range(steps):
        rows = rng.choice(len(weights), BATCH, p=weights)
        features, mask, port, neighbours, neighbour_mask = tensors(arrays, rows)
        new_features, new_mask, new_name = augment(rng, features.numpy(), mask.numpy(), name[rows], owner[rows])
        name_logits, owner_logits, kind_logits = net(
            torch.from_numpy(new_features), torch.from_numpy(new_mask), port, neighbours, neighbour_mask)
        loss = (loss_of(name_logits, torch.from_numpy(new_name))
                + .5 * loss_of(owner_logits, torch.from_numpy(owner[rows]))
                + .5 * loss_of(kind_logits, torch.from_numpy(kind[rows])))
        optimizer.zero_grad()
        loss.backward()
        nn.utils.clip_grad_norm_(net.parameters(), 1.)
        optimizer.step()
        schedule.step()
    net.eval()
    return net, loss.item()


def predict(net, arrays, chunk=2048):
    """[name, owner, kind] probabilities for every row."""
    parts = []
    with torch.no_grad():
        for start in range(0, len(arrays["y"]), chunk):
            rows = np.arange(start, min(start + chunk, len(arrays["y"])))
            parts.append([logits.softmax(1).numpy() for logits in net(*tensors(arrays, rows))])
    return [np.concatenate([part[head] for part in parts]) for head in range(3)]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--folds", help="JSON list of project index lists; not needed with --fold all")
    parser.add_argument("--fold", required=True, help="number of the held-out fold, or all")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    torch.set_num_threads(4)
    start = time.time()
    held_out = [] if args.fold == "all" else read_folds(args.folds)[int(args.fold)]
    net, loss = train(load_arrays(args.data, [i for i in stored_indexes(args.data) if i not in held_out]),
                      args.seed, args.epochs)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    torch.save(net.state_dict(), out / f"m{args.fold}_{args.seed}.pt")
    if held_out:
        predictions = predict(net, load_arrays(args.data, held_out))
        with open(out / f"pred{args.fold}_{args.seed}.pkl", "wb") as stream:
            pickle.dump(predictions, stream)
    print(f"fold {args.fold} seed {args.seed} params {sum(p.numel() for p in net.parameters())} "
          f"loss {loss:.4f} {time.time() - start:.0f}s")


if __name__ == "__main__":
    main()
