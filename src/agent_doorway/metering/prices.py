"""Model prices and exact costs.

Money is never a float here. Prices are ``Decimal`` USD per million tokens; a call's cost is an
integer number of micro-dollars (USD / 1,000,000). Because prices are per *million* tokens, the
cost in micro-dollars is simply ``tokens x price``, rounded up so a call is never free by rounding.
"""

import fnmatch
import math
from datetime import date
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent_doorway.providers.base import Usage

DEMO_SOURCE = "demo price, not a real price"


class PriceError(Exception):
    """A price file that can't be used. The message names the place, never a value."""


class ModelPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_mtok: Decimal = Field(ge=0)
    output_per_mtok: Decimal = Field(ge=0)
    source: str
    retrieved: date

    @field_validator("input_per_mtok", "output_per_mtok", mode="before")
    @classmethod
    def _exact(cls, value: Any) -> Any:
        # YAML reads 0.1 as a float; going through str keeps the price the author wrote.
        return str(value) if isinstance(value, float) else value


class PriceTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1, max_length=40)
    models: dict[str, ModelPrice]

    def price(self, model: str) -> ModelPrice | None:
        """Exact name first; otherwise the most specific (longest) matching glob."""
        if model in self.models:
            return self.models[model]
        globs = [name for name in self.models if any(c in name for c in "*?[")]
        matches = [name for name in globs if fnmatch.fnmatchcase(model, name)]
        return self.models[max(matches, key=len)] if matches else None


def load_prices(path: Path | None) -> PriceTable:
    """The price file at ``path``, or the one shipped with the package."""
    try:
        text = (
            path.read_text() if path else (resources.files(__package__) / "prices.yaml").read_text()
        )
        table = PriceTable.model_validate(yaml.safe_load(text))
    except (OSError, yaml.YAMLError) as exc:
        raise PriceError(f"price file can't be read ({type(exc).__name__})") from None
    except ValidationError as exc:
        first = exc.errors(include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        raise PriceError(f"price file: {where}: {first['msg']}") from None
    for name, entry in table.models.items():
        if entry.source != DEMO_SOURCE and not entry.source.startswith("https://"):
            raise PriceError(
                f"price file: models.{name}.source must be an https URL citing the price"
            )
    return table


def usd(micros: int) -> str:
    """Micro-dollars as USD with 6 decimals, e.g. 18000 -> "0.018000"."""
    return f"{Decimal(micros) / Decimal(1_000_000):.6f}"


def cost_micros(price: ModelPrice, usage: Usage) -> int:
    """Micro-dollars for one call, rounded up."""
    exact = usage.input_tokens * price.input_per_mtok + usage.output_tokens * price.output_per_mtok
    return math.ceil(exact)
