"""The port-reading transformer: one token for the port, one per candidate text and one per neighbouring port."""

import torch
from torch import nn

WIDTH = 64
KIND_COUNT = 5
INPUT_KEYS = ("f", "mk", "p", "n", "nk")


class PortReader(nn.Module):
    """Returns logits over the candidate texts plus "none" for the name and for the owner label, and the kind."""

    def __init__(self, text_features, port_features, neighbour_features, width=WIDTH):
        super().__init__()
        self.text = nn.Linear(text_features, width)
        self.port = nn.Linear(port_features, width)
        self.neighbour = nn.Linear(neighbour_features, width)
        layer = nn.TransformerEncoderLayer(width, 4, 128, 0.1, batch_first=True, norm_first=True)
        self.encoder = nn.TransformerEncoder(layer, 2, enable_nested_tensor=False)
        self.name = nn.Linear(width, 1)
        self.owner = nn.Linear(width, 1)
        self.absent = nn.Linear(width, 2)
        self.kind = nn.Linear(width, KIND_COUNT)

    def forward(self, texts, text_mask, port, neighbours, neighbour_mask):
        tokens = torch.cat([self.port(port)[:, None], self.text(texts), self.neighbour(neighbours)], 1)
        mask = torch.cat([torch.ones_like(text_mask[:, :1]), text_mask, neighbour_mask], 1)
        hidden = self.encoder(tokens, src_key_padding_mask=~mask)
        summary, candidates = hidden[:, 0], hidden[:, 1:1 + texts.shape[1]]
        absent = self.absent(summary)

        def choose(head, none):
            return torch.cat([head(candidates).squeeze(-1).masked_fill(~text_mask, -1e4), none[:, None]], 1)

        return choose(self.name, absent[:, 0]), choose(self.owner, absent[:, 1]), self.kind(summary)


def tensors(arrays, rows):
    """The model inputs of the given rows of a dataset dictionary."""
    return [torch.from_numpy(arrays[key][rows]) for key in INPUT_KEYS]
