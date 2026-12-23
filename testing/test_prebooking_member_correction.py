"""A corrected commercial ID must come from independently verified prior scope."""
import pytest
from app.insurance import prebooking_member_correction as correction

PAYER = {'stediId':'EXAMPLE', 'primaryPayerId':'12345'}
DETAILS = {'member_id':'ABC12345678','birth_date':'1980-01-01','relationship':'self','given_name':'','family_name':''}


def prior(member='ADC12345678', given='Pat', route='EXAMPLE', verified=True):
    return {'result': {'coverage':{'status':'active_today'},'eligibility_verification':'verified_active' if verified else 'rejected',
        'patient_birth_date':'1980-01-01','patient_given_name':given,'patient_family_name':'Example','payer_route_id':route,
        'patient_registration':{'member_id':member,'relationship':'Self'},'check_ids':['ec_test1','ec_test2']},
        'checkpoint':{'planning_scope':{'member_id':member.lower(),'verified_member':member.lower()}}}


@pytest.mark.parametrize('entered,verified,expected',[
    ('abc12345678','adc12345678',True),('abc12345678','abc12345679',True),('abc12345678','abc12346578',True),
    ('abc12345678','abc1234567',True),('abc12345678','abc123456789',True),('abc12345678','abc12345678',False),
    ('abc12345678','adc12345679',False),('abc12345678','xyz12345678',False)])
def test_bounded_typo(entered,verified,expected):
    assert correction.one_typo(entered,verified)==expected


def test_unique_prior_payer_verified_member_yields_candidate_not_new_identifier():
    found=correction.select_prior([prior(),prior()],DETAILS,PAYER)
    assert found is not None
    candidate, receipts=found
    assert candidate['member_id']=='ADC12345678' and candidate['given_name']=='Pat'
    assert receipts=={'ec_test1','ec_test2'}


@pytest.mark.parametrize('rows,details',[
    ([prior(),prior('AFC12345678',given='Other')],DETAILS),([prior(),prior(given='Other')],DETAILS),
    ([prior(verified=False)],DETAILS),([prior(route='OTHER')],DETAILS),
    ([prior()],{**DETAILS,'given_name':'Different'}),([prior()],{**DETAILS,'birth_date':'1980-01-02'})])
def test_no_correction_when_evidence_is_ambiguous_or_conflicts(rows,details):
    assert correction.select_prior(rows,details,PAYER) is None
