/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { GroupLossCard } from '../GroupLossCard';
import { groupLosses, windowMeans, type Progress } from '@/lib/forge';

const points = (values: number[]) => values.map((value, i) => ({ step: i + 1, value }));

describe('windowMeans', () => {
  it('averages each window of steps, placed at its last step that has a value', () => {
    expect(windowMeans([{ step: 1, value: 1 }, { step: 2, value: 3 }, { step: 3, value: 5 }, { step: 5, value: 7 }], 2))
      .toEqual([{ step: 2, value: 2 }, { step: 3, value: 5 }, { step: 5, value: 7 }]);
  });
});

describe('groupLosses', () => {
  it("takes the loss/<group> metrics of a progress, in the groups' order", () => {
    const progress = {
      metrics: { loss: points([1]), eval_loss: [], 'loss/subject_': points([2]), 'loss/object_': points([3]) },
    } as unknown as Progress;
    expect(groupLosses(progress).map((g) => g.group)).toEqual(['object_', 'subject_']);
    expect(groupLosses(null)).toEqual([]);
  });
});

describe('GroupLossCard', () => {
  it('lists every group with its mean of the last window, and charts at most four', () => {
    const groups = ['a', 'b', 'c', 'd', 'e'].map((group, i) => ({ group, points: points([i, i + 2]) }));
    render(<GroupLossCard groups={groups} />);
    for (const g of ['a', 'b', 'c', 'd', 'e']) {
      expect(screen.getByRole('checkbox', { name: `Show ${g} on the chart` })).toBeInTheDocument();
    }
    expect(screen.getAllByRole('checkbox', { checked: true })).toHaveLength(4);
    expect(screen.getByRole('checkbox', { name: 'Show e on the chart' })).not.toBeChecked();
    // Group e logged 4 and 6: their mean over the last 100 steps
    expect(screen.getAllByRole('row').at(-1)).toHaveTextContent('5.00');
  });
});
