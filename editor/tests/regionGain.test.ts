import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
    hasRegionSelector,
    isFieldOperatorExpression,
    lexFieldOperator,
    parseFieldOperatorAST,
    resolveRegionBreakpoints,
    validateFieldOperatorExpression,
} from '../../ermes/ts/slotLanguage.ts';
import { resolveFieldOperatorTimeline } from '../../ermes/ts/fieldOperatorTimeline.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const fixturePath = path.resolve(__dirname, '../../tests/fixtures/region_gain_parity_fixture.json');
const fixture = JSON.parse(fs.readFileSync(fixturePath, 'utf-8'));

test('region selector: @(...) and at(...) produce identical validation and breakpoints', () => {
    for (const c of fixture.valid_cases) {
        assert.equal(hasRegionSelector(c.expr), true, `${c.name}: expr should be detected`);
        assert.equal(hasRegionSelector(c.pair_expr), true, `${c.name}: pair_expr should be detected`);
        assert.equal(isFieldOperatorExpression(c.expr), true, `${c.name}: expr isFieldOperator`);
        assert.equal(isFieldOperatorExpression(c.pair_expr), true, `${c.name}: pair_expr isFieldOperator`);

        const errA = validateFieldOperatorExpression(c.expr, 'numeric', { allowRegions: true, hasTempo: true });
        const errB = validateFieldOperatorExpression(c.pair_expr, 'numeric', { allowRegions: true, hasTempo: true });
        assert.equal(errA, null, `${c.name} expr err: ${errA}`);
        assert.equal(errB, null, `${c.name} pair_expr err: ${errB}`);

        const resA = resolveRegionBreakpoints(c.expr, {
            fallback: c.fallback,
            bpm: c.bpm,
            cutStartSec: c.cutStartSec,
            cutEndSec: c.cutEndSec,
        });
        const resB = resolveRegionBreakpoints(c.pair_expr, {
            fallback: c.fallback,
            bpm: c.bpm,
            cutStartSec: c.cutStartSec,
            cutEndSec: c.cutEndSec,
        });
        assert.deepEqual(resA, resB, `${c.name}: @(...) vs at(...) breakpoints must match identically`);

        const astA = parseFieldOperatorAST(c.expr);
        assert.ok(astA.items.some(it => it.kind === 'region'), `${c.name}: AST must include region node`);
    }
});

test('region selector: invalid cases rejected with clear errors', () => {
    for (const c of fixture.invalid_cases) {
        const err = validateFieldOperatorExpression(c.expr, c.kind, {
            allowRegions: c.allowRegions,
            hasTempo: c.hasTempo,
        });
        assert.ok(typeof err === 'string' && err.length > 0, `${c.name}: expected validation error for ${c.expr}`);
    }
});

test('region selector: word boundary prevents matching hat(...)', () => {
    assert.equal(hasRegionSelector('hat(0.1..0.2, -3)'), false);
    assert.deepEqual(lexFieldOperator('0 at(1.0..1.2, -3)'), ['0', 'at(1.0..1.2, -3)']);
    assert.deepEqual(lexFieldOperator('0 @(1.0..1.2, -3)'), ['0', '@(1.0..1.2, -3)']);
});

test('fieldOperatorTimeline: resolves chain gain region and rejects non-gain chain param', () => {
    const okRes = resolveFieldOperatorTimeline({
        expression: '0 at(0.2..0.4, -3, 10ms)',
        fieldKey: 'chain.post_gain_1.gain_db',
        bpm: 120,
        totalDurationSec: 1.0,
        clipStartSec: 0.0,
        clipDurationSec: 1.0,
        min: -36,
        max: 12,
        unit: 'dB',
        fallback: 0,
    });
    assert.equal(okRes.valid, true, okRes.error ?? undefined);
    assert.equal(okRes.semantics, 'time_region');
    assert.ok(okRes.points.length >= 3);

    const badRes = resolveFieldOperatorTimeline({
        expression: '0 @(0.2..0.4, -3)',
        fieldKey: 'chain.eq_1.b2_gain',
        bpm: 120,
        totalDurationSec: 1.0,
        min: -18,
        max: 18,
        unit: 'dB',
        fallback: 0,
    });
    assert.equal(badRes.valid, false);
    assert.ok(badRes.error && badRes.error.includes('bus gain'));
});
