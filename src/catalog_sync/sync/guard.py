"""Per-account deletion cap (pure).

A plan that deletes a large share of an account's listings usually means bad input
(a truncated feed forced through, a wrong store_id), not intent. Up to
``free_allowance`` deletions always go through; above that, they are blocked when they
exceed ``max_ratio`` of the account's managed listings (duplicates included), unless
the run says ``--allow-mass-delete``. Blocking holds back the deletions only: the
account's creates and updates still run.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DeleteGuard:
    deletes: int
    managed: int  # listings with a sku in the account, as fetched
    free_allowance: int
    max_ratio: float
    allow_mass_delete: bool

    @property
    def ratio(self) -> float:
        return self.deletes / self.managed if self.managed else 0.0

    @property
    def exceeded(self) -> bool:
        return self.deletes > self.free_allowance and self.ratio > self.max_ratio

    @property
    def blocked(self) -> bool:
        return self.exceeded and not self.allow_mass_delete

    @property
    def message(self) -> str:
        return (
            f"{self.deletes} retiradas de {self.managed} anuncios gestionados "
            f"({self.ratio:.0%}; por encima de {self.free_allowance}, "
            f"el máximo es {self.max_ratio:.0%})"
        )


def check_deletes(
    deletes: int,
    managed: int,
    *,
    free_allowance: int,
    max_ratio: float,
    allow_mass_delete: bool,
) -> DeleteGuard:
    return DeleteGuard(deletes, managed, free_allowance, max_ratio, allow_mass_delete)
