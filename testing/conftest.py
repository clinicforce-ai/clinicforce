"""Synthetic active clinic CPT configuration for offline backend tests."""

import pytest

from app.insurance import cpt_policy, cpt_policy_seed, network_participation


@pytest.fixture(autouse=True)
def active_nmct_cpt_policy(monkeypatch):
    def synthetic_policy(practice_id):
        if not network_participation.is_nmct_practice(practice_id):
            return None
        return {'practice_id': practice_id, 'version': 1, **cpt_policy_seed.active_config()}
    monkeypatch.setattr(cpt_policy, 'load', synthetic_policy)
