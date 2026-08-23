"""Importing this package registers every side bot."""

from .base import REGISTRY, Bot, Context, bots_for, register  # noqa: F401
from . import (  # noqa: F401
    grid, locator, search, fetchpage, extract, classify,
    geo, stake, resolve, validate, export, watch,
)

__all__ = ["REGISTRY", "Bot", "Context", "bots_for", "register"]
