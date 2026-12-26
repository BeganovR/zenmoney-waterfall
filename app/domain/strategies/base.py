from abc import ABC, abstractmethod
from collections.abc import Sequence

from app.domain.models import BudgetSnapshot, Plan, Receipt


class AllocationStrategy(ABC):
    @abstractmethod
    def compute_plan(self, snapshot: BudgetSnapshot, receipts: Sequence[Receipt]) -> Plan:
        raise NotImplementedError
