"""A node to register in the node tests."""

import dataclasses
from typing import TypedDict, Unpack

from workbench.nodes import INFERENCE, Registration


class RegistrationOverrides(TypedDict, total=False):
    """The fields of a `Registration` these tests vary."""

    name: str
    addresses: list[str]
    capabilities: list[str]
    model: str | None
    gpu: str | None


def a_node(**overrides: Unpack[RegistrationOverrides]) -> Registration:
    """What a node says when it registers."""
    node = Registration(
        name="homebox-node-1",
        addresses=["192.168.1.155", "100.120.132.42"],
        capabilities=[INFERENCE],
        model="qwen2.5-coder:7b",
        gpu="NVIDIA GeForce RTX 3070 Laptop GPU, 8192 MiB",
    )
    return dataclasses.replace(node, **overrides)
