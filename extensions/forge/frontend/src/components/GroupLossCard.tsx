/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { TkCard, TkCardContent, TkCardDescription, TkCardHeader, TkCardTitle } from 'thinkube-style/components/cards-data';
import { TkCheckbox, TkSelect, TkSelectContent, TkSelectItem, TkSelectTrigger, TkSelectValue } from 'thinkube-style/components/forms-inputs';
import { TkTable, TkTableBody, TkTableCell, TkTableHead, TkTableHeader, TkTableRow } from 'thinkube-style/components/tables';
import { CompareChart, SERIES } from '@/components/CompareChart';
import { WINDOWS } from '@/components/ReferenceCard';
import { windowMeans, type Point } from '@/lib/forge';

/** The mean of the values of the last `window` steps that have one */
function lastMean(points: Point[], window: number): number | null {
  if (points.length === 0) return null;
  const from = points[points.length - 1].step - window + 1;
  const last = points.filter((p) => p.step >= from);
  return last.reduce((sum, p) => sum + p.value, 0) / last.length;
}

/**
 * The loss of each group, the chosen groups on one chart (at most as many as the chart has colours) and every group
 * in a table:
 * - train: a choice run's training loss by training group (recipe.train_group_column), logged at every step and
 *   noisy, so shown as its mean by window, with each group's mean over the last window;
 * - eval: its evaluation loss by the evaluation rows' group, logged at each evaluation and shown as logged, with
 *   each group's last value.
 */
export function GroupLossCard({ groups, kind = 'train' }: { groups: { group: string; points: Point[] }[]; kind?: 'train' | 'eval' }) {
  const { t } = useTranslation();
  const [size, setSize] = useState(100);
  const [shown, setShown] = useState<string[]>(() => groups.slice(0, SERIES.length).map((g) => g.group));
  const chosen = groups.filter((g) => shown.includes(g.group));
  const text = kind === 'train' ? 'groupLoss' : 'evalGroupLoss';

  const toggle = (group: string, on: boolean) =>
    setShown((now) => (on ? [...now, group].slice(-SERIES.length) : now.filter((g) => g !== group)));

  return (
    <TkCard>
      <TkCardHeader>
        <TkCardTitle>{t(`${text}.title`)}</TkCardTitle>
        <TkCardDescription>{t(`${text}.help`, { most: SERIES.length })}</TkCardDescription>
      </TkCardHeader>
      <TkCardContent className="space-y-4">
        {kind === 'train' && (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span>{t('groupLoss.window')}</span>
            <TkSelect value={String(size)} onValueChange={(v) => setSize(Number(v))}>
              <TkSelectTrigger className="w-32" aria-label={t('groupLoss.window')}><TkSelectValue /></TkSelectTrigger>
              <TkSelectContent>
                {WINDOWS.map((w) => <TkSelectItem key={w} value={String(w)}>{t('groupLoss.steps', { steps: w })}</TkSelectItem>)}
              </TkSelectContent>
            </TkSelect>
          </div>
        )}
        <CompareChart series={chosen.map((g) => ({
          name: g.group, points: kind === 'train' ? windowMeans(g.points, size) : g.points,
        }))} />
        <div className="overflow-x-auto">
          <TkTable>
            <TkTableHeader>
              <TkTableRow>
                <TkTableHead>{t('groupLoss.shown')}</TkTableHead>
                <TkTableHead>{t('groupLoss.group')}</TkTableHead>
                <TkTableHead className="text-right">
                  {kind === 'train' ? t('groupLoss.lastMean', { steps: size }) : t('evalGroupLoss.last')}
                </TkTableHead>
                <TkTableHead className="text-right">{kind === 'train' ? t('groupLoss.logged') : t('evalGroupLoss.step')}</TkTableHead>
              </TkTableRow>
            </TkTableHeader>
            <TkTableBody>
              {groups.map((g) => {
                const on = shown.includes(g.group);
                const last = g.points[g.points.length - 1];
                const value = kind === 'train' ? lastMean(g.points, size) : last?.value ?? null;
                return (
                  <TkTableRow key={g.group}>
                    <TkTableCell>
                      <TkCheckbox checked={on} onCheckedChange={(v) => toggle(g.group, v === true)}
                                  aria-label={t('groupLoss.show', { group: g.group })} />
                    </TkTableCell>
                    <TkTableCell className="text-xs">{g.group}</TkTableCell>
                    <TkTableCell className="text-right tabular-nums text-xs">{value === null ? '–' : value.toPrecision(3)}</TkTableCell>
                    <TkTableCell className="text-right tabular-nums text-xs">
                      {kind === 'train' ? g.points.length.toLocaleString() : last ? last.step.toLocaleString() : '–'}
                    </TkTableCell>
                  </TkTableRow>
                );
              })}
            </TkTableBody>
          </TkTable>
        </div>
      </TkCardContent>
    </TkCard>
  );
}
