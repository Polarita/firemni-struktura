/**
 * Sdílený pomocník samo-dokumentujících E2E testů živé příručky Polarita (Balíček S6 / Blok 18).
 *
 * Pravidla (fail-closed):
 * 1. Cílová URL pochází výhradně z proměnné POLARITA_E2E_BASE_URL (zákaz produkčních domén).
 * 2. Každý krok uloží deterministický snímek obrazovky (PNG, maskování [data-e2e-mask])
 *    a zapíše záznam do manifestu JSON v POLARITA_E2E_MANUAL_DIR/manifest/<chapterId>.json.
 * 3. Testovací prostředí používá výhradně syntetická data (0 PII, 0 tajemství).
 */

import { mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';

import { expect, test, type Page } from '@playwright/test';

export const MANUAL_DIR = process.env.POLARITA_E2E_MANUAL_DIR ?? 'manual-out';

export interface Kapitola {
  id: string;
  title: string;
}

export type Krok = (page: Page, popisek: string) => Promise<void>;

interface ManifestStep {
  order: number;
  caption: string;
  screenshot: string;
  path: string;
}

interface Manifest {
  chapterId: string;
  chapterTitle: string;
  specFile: string;
  steps: ManifestStep[];
}

const stepCounters = new Map<string, number>();

function slugify(text: string): string {
  return text
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

export function requireBaseUrl(rawUrl: string | undefined = process.env.POLARITA_E2E_BASE_URL): string {
  if (!rawUrl || !rawUrl.trim()) {
    throw new Error('Není nastavena proměnná prostředí POLARITA_E2E_BASE_URL (fail-closed).');
  }
  const parsed = new URL(rawUrl.trim());
  const host = parsed.hostname.toLowerCase();
  if (parsed.username || parsed.password) {
    throw new Error('POLARITA_E2E_BASE_URL nesmí obsahovat přihlašovací údaje v URL.');
  }
  if (host === 'polarita.cz' || host.endsWith('.polarita.cz') || host.endsWith('mojedatovaschranka.cz')) {
    throw new Error(`Zakázaná produkční doména v POLARITA_E2E_BASE_URL: ${host}`);
  }
  const isLocalHttp = parsed.protocol === 'http:' && (host === 'localhost' || host === '127.0.0.1' || host === '[::1]');
  const isTestHttps = parsed.protocol === 'https:' && (host.endsWith('.example.test') || host.endsWith('.local') || host.endsWith('.test') || host === 'localhost' || host === '127.0.0.1');
  if (!isLocalHttp && !isTestHttps) {
    throw new Error(`Nepovolená testovací adresa v POLARITA_E2E_BASE_URL: ${rawUrl}`);
  }
  return parsed.toString();
}

export async function assertTestEnvironment(page: Page): Promise<void> {
  await expect(page.getByTestId('env-banner')).toContainText('TESTOVACÍ PROSTŘEDÍ');
}

export function vytvorKrok(kapitola: Kapitola): Krok {
  if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(kapitola.id)) {
    throw new Error(`Neplatné id kapitoly: ${kapitola.id}`);
  }
  return async function krok(page: Page, popisek: string): Promise<void> {
    const info = test.info();
    await test.step(popisek, async () => {
      const counterKey = `${info.testId}#retry-${info.retry}`;
      const order = (stepCounters.get(counterKey) ?? 0) + 1;
      stepCounters.set(counterKey, order);

      const screenshotName = `${kapitola.id}-${String(order).padStart(2, '0')}-${slugify(popisek).slice(0, 48)}.png`;
      const screenshotDir = path.join(MANUAL_DIR, 'screenshots');
      const manifestDir = path.join(MANUAL_DIR, 'manifest');
      const manifestFile = path.join(manifestDir, `${kapitola.id}.json`);
      const manifestTmp = path.join(manifestDir, `.${kapitola.id}.${process.pid}.tmp`);

      await mkdir(screenshotDir, { recursive: true });
      await mkdir(manifestDir, { recursive: true });

      await page.screenshot({
        path: path.join(screenshotDir, screenshotName),
        animations: 'disabled',
        caret: 'hide',
        mask: [page.locator('[data-e2e-mask]')],
      });

      let manifest: Manifest = {
        chapterId: kapitola.id,
        chapterTitle: kapitola.title,
        specFile: path.basename(info.file),
        steps: [],
      };
      if (order > 1) {
        manifest = JSON.parse(await readFile(manifestFile, 'utf8')) as Manifest;
      }

      manifest.steps.push({
        order,
        caption: popisek,
        screenshot: path.posix.join('screenshots', screenshotName),
        path: new URL(page.url()).pathname,
      });

      await writeFile(manifestTmp, `${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
      await rename(manifestTmp, manifestFile);
    });
  };
}
