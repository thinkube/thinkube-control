/*
 * Copyright Alejandro Martínez Corriá and the Thinkube contributors
 * SPDX-License-Identifier: Apache-2.0
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { TkButton } from 'thinkube-style/components/buttons-badges';
import { TkCard, TkCardContent, TkCardDescription, TkCardHeader, TkCardTitle } from 'thinkube-style/components/cards-data';
import { TkErrorAlert } from 'thinkube-style/components/feedback';
import { TkSelect, TkSelectContent, TkSelectItem, TkSelectTrigger, TkSelectValue } from 'thinkube-style/components/forms-inputs';
import { TkTable, TkTableBody, TkTableCell, TkTableHead, TkTableHeader, TkTableRow } from 'thinkube-style/components/tables';
import { CompareChart } from '@/components/CompareChart';
import { failure, forge, runLabel, windowSeries, type EvalPair, type ReferenceComparison, type Run } from '@/lib/forge';

/** The window sizes, in steps, the comparison is shown by */
export const WINDOWS = [50, 100, 500, 1000];

function share(value: number | null): string {
  return value === null ? '–' : `${(value * 100).toFixed(1)} %`;
}

/** The evaluation losses of the two runs, overall and by group: at the last step both evaluated, this run's, the
 * reference's and their difference, and the mean difference over every step both evaluated. */
function EvalComparison({ evaluation }: { evaluation: NonNullable<ReferenceComparison['evaluation']> }) {
  const { t } = useTranslation();
  if (evaluation.differences.length > 0) {
    return (
      <p className="text-xs text-muted-foreground">
        {t('reference.evalNotCompared', { why: evaluation.differences.join('; ') })}
      </p>
    );
  }
  if (evaluation.loss.length === 0) return <p className="text-xs text-muted-foreground">{t('reference.evalNoCommon')}</p>;
  const lines: [string, EvalPair[]][] = [[t('reference.evalAll'), evaluation.loss], ...Object.entries(evaluation.groups)];
  return (
    <div className="overflow-x-auto">
      <p className="text-sm font-medium mb-2">{t('reference.evalTitle')}</p>
      <TkTable aria-label={t('reference.evalTitle')}>
        <TkTableHeader>
          <TkTableRow>
            <TkTableHead>{t('groupLoss.group')}</TkTableHead>
            <TkTableHead className="text-right">{t('reference.evalStep')}</TkTableHead>
            <TkTableHead className="text-right">{t('reference.evalThis')}</TkTableHead>
            <TkTableHead className="text-right">{t('reference.evalReference')}</TkTableHead>
            <TkTableHead className="text-right">{t('reference.difference')}</TkTableHead>
            <TkTableHead className="text-right">{t('reference.evalMeanDifference')}</TkTableHead>
          </TkTableRow>
        </TkTableHeader>
        <TkTableBody>
          {lines.map(([group, pairs]) => {
            const last = pairs[pairs.length - 1];
            const mean = pairs.length ? pairs.reduce((sum, p) => sum + p.difference, 0) / pairs.length : null;
            return (
              <TkTableRow key={group}>
                <TkTableCell className="text-xs">{group}</TkTableCell>
                <TkTableCell className="text-right tabular-nums text-xs">{last ? last.step.toLocaleString() : '–'}</TkTableCell>
                <TkTableCell className="text-right tabular-nums text-xs">{last ? last.value.toPrecision(3) : '–'}</TkTableCell>
                <TkTableCell className="text-right tabular-nums text-xs">{last ? last.reference_value.toPrecision(3) : '–'}</TkTableCell>
                <TkTableCell className="text-right tabular-nums text-xs">{last ? last.difference.toPrecision(3) : '–'}</TkTableCell>
                <TkTableCell className="text-right tabular-nums text-xs">{mean === null ? '–' : mean.toPrecision(3)}</TkTableCell>
              </TkTableRow>
            );
          })}
        </TkTableBody>
      </TkTable>
    </div>
  );
}

/**
 * The run's training loss beside a reference run's on the same steps: both runs' mean loss by window on one chart,
 * their difference by window (this run less the reference), and the share of the common steps where this run is
 * lower. Forge refuses a reference that does not read the same samples at each step, and says what differs.
 */
export function ReferenceCard({ run, onChange }: { run: Run; onChange: (run: Run) => void }) {
  const { t } = useTranslation();
  const [runs, setRuns] = useState<Run[]>([]);
  const [size, setSize] = useState(100);
  const [found, setFound] = useState<ReferenceComparison | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    forge.runs()
      .then((all) => setRuns(all.filter((r) => r.id !== run.id && r.kind !== 'task')))
      .catch((e) => setError(failure(e)));
  }, [run.id]);

  useEffect(() => {
    setFound(null);
    if (!run.reference_run_id) return;
    forge.reference(run.id, size)
      .then((f) => { setFound(f); setError(null); })
      .catch((e) => setError(failure(e)));
  }, [run.id, run.reference_run_id, size]);

  const choose = async (referenceId: string | null) => {
    setSaving(true);
    setError(null);
    try {
      onChange(await forge.setReference(run.id, referenceId));
    } catch (e) {
      setError(failure(e));
    } finally {
      setSaving(false);
    }
  };

  const difference = found
    ? [{ name: t('reference.difference'), points: found.windows.map((w) => ({ step: w.from + w.steps - 1, value: w.difference })) }]
    : [];

  return (
    <TkCard>
      <TkCardHeader>
        <TkCardTitle>{t('reference.title')}</TkCardTitle>
        <TkCardDescription>{t('reference.help')}</TkCardDescription>
      </TkCardHeader>
      <TkCardContent className="space-y-4">
        <div className="flex flex-wrap items-end gap-2">
          <div className="min-w-64">
            <TkSelect value={run.reference_run_id ?? ''} onValueChange={(v) => choose(v)} disabled={saving}>
              <TkSelectTrigger aria-label={t('reference.choose')}>
                <TkSelectValue placeholder={t('reference.choose')} />
              </TkSelectTrigger>
              <TkSelectContent>
                {runs.map((r) => (
                  <TkSelectItem key={r.id} value={r.id}>
                    {`${runLabel(r)} · ${r.status}`}
                  </TkSelectItem>
                ))}
              </TkSelectContent>
            </TkSelect>
          </div>
          {run.reference_run_id && (
            <TkButton intent="secondary" disabled={saving} onClick={() => choose(null)}>
              {t('reference.remove')}
            </TkButton>
          )}
          {run.reference_run_id && (
            <div className="min-w-32">
              <TkSelect value={String(size)} onValueChange={(v) => setSize(Number(v))}>
                <TkSelectTrigger aria-label={t('reference.window')}>
                  <TkSelectValue />
                </TkSelectTrigger>
                <TkSelectContent>
                  {WINDOWS.map((w) => (
                    <TkSelectItem key={w} value={String(w)}>
                      {t('reference.windowOf', { steps: w })}
                    </TkSelectItem>
                  ))}
                </TkSelectContent>
              </TkSelect>
            </div>
          )}
        </div>

        {error && <TkErrorAlert title={t('reference.failed')}>{error}</TkErrorAlert>}

        {found && (
          <div className="space-y-4">
            <p className="text-sm">
              <Link className="underline" to={`/runs/${found.reference.id}`}>{runLabel(found.reference)}</Link>
              {' · '}
              {t('reference.summary', {
                common: found.common_steps.toLocaleString(),
                lower: share(found.lower_share),
                higher: share(found.higher_share),
                equal: share(found.equal_share),
              })}
            </p>
            {found.mean_difference !== null && (
              <p className="text-xs text-muted-foreground">
                {t('reference.meanDifference', { value: found.mean_difference.toPrecision(3) })}
              </p>
            )}
            <div>
              <p className="text-sm font-medium mb-2">{t('reference.curves', { steps: size })}</p>
              <CompareChart series={windowSeries(found, run)} />
            </div>
            <div>
              <p className="text-sm font-medium mb-2">{t('reference.differenceTitle', { steps: size })}</p>
              <CompareChart series={difference} />
            </div>
            {found.evaluation && <EvalComparison evaluation={found.evaluation} />}
          </div>
        )}
      </TkCardContent>
    </TkCard>
  );
}
