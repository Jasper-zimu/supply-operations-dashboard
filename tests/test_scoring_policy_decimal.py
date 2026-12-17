from decimal import Decimal

from app.scoring_policy import project_supplier, weekly_delta


def test_exact_decimal_thresholds_keep_confirmed_weekly_rules():
    assert weekly_delta('refund', Decimal('0.02')) == 0
    assert weekly_delta('refund', Decimal('0.005')) == 0
    assert weekly_delta('shortage', Decimal('0.05')) == 0
    assert weekly_delta('shortage', Decimal('0.01')) == 0
    assert weekly_delta('late', Decimal('0.97')) == -5
    assert weekly_delta('late', Decimal('0.995')) == 2


def test_historical_refund_batches_do_not_affect_current_balance():
    batches = [('refund', f'2026-11-{day}', [dict(supplier='S1', skus=['SKU-01'],
                 numerator=n, denominator=d)])
               for day, n, d in [(19, .80, 5), (20, .10, 5), (21, .70, 35), (22, 0, 0)]]
    result = project_supplier('S1', batches, '2026-11-22')
    assert result['events'] == []
    assert result['score'] == 100
