/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { ReferenceCard } from '../ReferenceCard';
import { forge, windowSeries, type ReferenceComparison, type Run } from '@/lib/forge';

const run = { id: 'r1', name: 'mixed4', kind: 'finetune', reference_run_id: 'r0' } as unknown as Run;
const comparison: ReferenceComparison = {
  reference: { id: 'r0', name: 'mixed3', status: 'completed' },
  window: 100,
  common_steps: 1001,
  steps: 1001,
  reference_steps: 26697,
  mean_difference: -0.0123,
  lower_share: 0.623,
  higher_share: 0.377,
  equal_share: 0,
  windows: [
    { from: 1, to: 100, steps: 100, mean: 2.0, reference_mean: 2.1, difference: -0.1 },
    { from: 101, to: 200, steps: 100, mean: 1.5, reference_mean: 1.4, difference: 0.1 },
  ],
};

describe('windowSeries', () => {
  it('puts each window at its last step, one curve for each run', () => {
    expect(windowSeries(comparison, run)).toEqual([
      { name: 'mixed4 (r1)', points: [{ step: 100, value: 2.0 }, { step: 200, value: 1.5 }] },
      { name: 'mixed3 (r0)', points: [{ step: 100, value: 2.1 }, { step: 200, value: 1.4 }] },
    ]);
  });
});

describe('ReferenceCard', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(forge, 'runs').mockResolvedValue([run, { id: 'r0', name: 'mixed3', kind: 'finetune' } as unknown as Run]);
  });

  it('shows the shares of the common steps where this run is lower and higher', async () => {
    vi.spyOn(forge, 'reference').mockResolvedValue(comparison);
    render(<MemoryRouter><ReferenceCard run={run} onChange={() => {}} /></MemoryRouter>);
    expect(await screen.findByText(/1,001 common steps: this run is lower on 62.3 %, higher on 37.7 %/)).toBeInTheDocument();
    expect(screen.getByText(/Mean difference \(this run less the reference\): -0.0123/)).toBeInTheDocument();
    expect(forge.reference).toHaveBeenCalledWith('r1', 100);
  });

  it("shows Forge's refusal of a pair that reads other samples at each step", async () => {
    vi.spyOn(forge, 'reference').mockRejectedValue({
      isAxiosError: true,
      response: { status: 409, data: { detail: 'mixed4 and mixed3 do not read the same samples at each step: samples per update: 4 in mixed4, 8 in mixed3' } },
    });
    render(<MemoryRouter><ReferenceCard run={run} onChange={() => {}} /></MemoryRouter>);
    expect(await screen.findByText(/samples per update: 4 in mixed4, 8 in mixed3/)).toBeInTheDocument();
  });

  it('compares the evaluation losses by group at the steps both runs evaluated', async () => {
    vi.spyOn(forge, 'reference').mockResolvedValue({
      ...comparison,
      evaluation: {
        differences: [],
        loss: [{ step: 500, value: 0.9, reference_value: 1.0, difference: -0.1 }],
        groups: { who_: [{ step: 500, value: 0.8, reference_value: 0.6, difference: 0.2 }] },
      },
    });
    render(<MemoryRouter><ReferenceCard run={run} onChange={() => {}} /></MemoryRouter>);
    const table = await screen.findByRole('table', { name: 'Evaluation loss at the steps both runs evaluated' });
    expect(table).toHaveTextContent('All rows');
    expect(table).toHaveTextContent('who_');
    expect(table).toHaveTextContent('-0.100');
  });

  it('says why the evaluation losses are not compared', async () => {
    vi.spyOn(forge, 'reference').mockResolvedValue({
      ...comparison,
      evaluation: { differences: ['mixed3 (r0) evaluates on no evaluation set apart from its dataset'], loss: [], groups: {} },
    });
    render(<MemoryRouter><ReferenceCard run={run} onChange={() => {}} /></MemoryRouter>);
    expect(await screen.findByText(/Evaluation losses not compared: mixed3 \(r0\) evaluates on no evaluation set/)).toBeInTheDocument();
  });

  it('asks for nothing while the run has no reference', () => {
    const spy = vi.spyOn(forge, 'reference');
    render(<MemoryRouter><ReferenceCard run={{ ...run, reference_run_id: null }} onChange={() => {}} /></MemoryRouter>);
    expect(spy).not.toHaveBeenCalled();
    expect(screen.queryByText(/Remove the reference/)).not.toBeInTheDocument();
  });
});
