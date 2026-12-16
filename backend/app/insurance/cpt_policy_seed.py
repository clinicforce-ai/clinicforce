"""Active NMCT inventory from the supplied July–December 2026 aggregate export.

These counts are patient-month-code observations, not confirmed encounters or orders.
They authorize candidates only when the current visit supports the service.
"""

FREQUENCY = {
    '11104': 22, '11105': 22, '17999': 2, '20552': 2, '20553': 3,
    '64405': 2, '64611': 1, '64612': 11, '64615': 10, '64616': 19,
    '64642': 8, '64999': 4, '76882': 31, '76942': 13, '93000': 1,
    '95724': 4, '95812': 2, '95816': 4, '95874': 3, '95885': 81,
    '95886': 130, '95887': 5, '95908': 4, '95909': 33, '95910': 34,
    '95911': 69, '95912': 17, '95913': 54, '95970': 3, '95983': 19,
    '95984': 9, '98000': 1, '98002': 2, '98005': 6, '98006': 10,
    '99051': 1, '99203': 58, '99204': 479, '99205': 234, '99212': 1,
    '99213': 47, '99214': 257, '99215': 26, 'G2211': 47, 'J0585': 28,
    'J0588': 3, 'J2003': 4, 'J7336': 1,
}

FAMILIES = {
    'new_patient_office': ['99203', '99204', '99205'],
    'returning_patient_office': ['99212', '99213', '99214', '99215'],
    'emg': ['95885', '95886', '95887'],
    'ncs': ['95907', '95908', '95909', '95910', '95911', '95912', '95913'],
    'botulinum_toxin': ['64611', '64612', '64615', '64616', '64642'],
    'drug_codes': ['J0585', 'J0588', 'J2003', 'J7336'],
    'guidance_ultrasound': ['95874', '76882', '76942'],
    'dbs': ['95970', '95983', '95984'],
    'skin_biopsy': ['11104', '11105'],
    'eeg': ['95724', '95812', '95816'],
    'pain_management': ['20552', '20553', '64405'],
    'telemedicine': ['98000', '98002', '98005', '98006'],
    'other': ['G2211', '93000', '99051', '17999', '64999'],
}

MANUAL_REVIEW_ONLY = ['17999', '64999', '93000', '99051', 'J7336']
ADDITIONAL_EVIDENCE = ['95874', '76942', 'J0585', 'J0588', 'J2003', 'G2211']
PROSPECTIVE_CODES = ['95907']  # Requested NMCT NCS planning range; absent from the historical aggregate.


def active_config() -> dict:
    """Return the initial active policy with no inferred procedure protocols."""
    return {
        'source': {'type': 'supplied_historical_clinic_procedure_aggregate',
                   'period_start': '2026-07', 'period_end': '2026-12',
                   'historical_entries': 1884, 'clinical_entries': 1827,
                   'unique_patient_accounts': 561, 'unique_patient_months': 1140,
                   'clinical_code_count': 48, 'verification': 'supplied_not_independently_replayed'},
        'families': {name: list(codes) for name, codes in FAMILIES.items()},
        'historical_frequency': dict(FREQUENCY),
        'approved_prospective_codes': list(PROSPECTIVE_CODES),
        'manual_review_only': list(MANUAL_REVIEW_ONLY),
        'additional_evidence_required': list(ADDITIONAL_EVIDENCE),
        'blocked_codes': ['NOSHW'],
        'estimation_defaults': {'new_patient': '99204', 'returning_patient': '99213'},
        'approved_procedure_protocols': {},
    }


def original_config() -> dict:
    """Exact revision-1 seed, for a guarded one-time upgrade only."""
    config = active_config()
    config.pop('approved_prospective_codes')
    config['families']['ncs'].remove('95907')
    return config
