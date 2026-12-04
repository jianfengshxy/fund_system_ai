from __future__ import annotations

from src.business.portfolio_plan.index_portfolio_plan import create_plan_by_group_for_index_funds, dissolve_plan_by_group_for_index_funds
from src.common.constant import DEFAULT_USER


def create(event, context):
    create_plan_by_group_for_index_funds(DEFAULT_USER, "指数基金组合", 200000.0, 10000.0)


def dissolve(event, context):
    dissolve_plan_by_group_for_index_funds(DEFAULT_USER, "指数基金组合")

