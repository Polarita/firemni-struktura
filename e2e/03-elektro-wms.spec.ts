import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_FILE_NO = 'POL-2099-00001';
const SYNTHETIC_SKU = 'JISTIC-B16-TEST';
const SYNTHETIC_VAN = 'VAN-101-01';
const ISSUE_QTY = 2;

const CHAPTER = {
  id: '03-elektro-wms',
  title: 'Výdej materiálu z Elektro WMS (MAIN-101)',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Výdej položky z centrálního skladu MAIN-101 na dodávku a ověření zůstatku', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/wms/MAIN-101', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /MAIN-101|Elektro WMS/i })).toBeVisible();
    const balanceLocator = page.getByTestId(`wms-balance-${SYNTHETIC_SKU}`);
    await expect(balanceLocator).toBeVisible();
    const beforeBalanceRaw = (await balanceLocator.textContent()) ?? '';
    const beforeMatch = beforeBalanceRaw.match(/\d+/);
    expect(beforeMatch).not.toBeNull();
    const beforeBalance = Number(beforeMatch![0]);
    expect(beforeBalance).toBeGreaterThanOrEqual(ISSUE_QTY);
    await krok(page, `Ve skladu MAIN-101 ověřte aktuální dostupný zůstatek položky ${SYNTHETIC_SKU} před výdejem.`);

    await page.getByLabel(/Spis|Zakázka/i).fill(SYNTHETIC_FILE_NO);
    await page.getByLabel(/Kód položky|SKU/i).fill(SYNTHETIC_SKU);
    await page.getByLabel(/Množství/i).fill(String(ISSUE_QTY));
    await page.getByLabel(/Cílový sklad|Dodávka/i).selectOption(SYNTHETIC_VAN);
    await page.getByRole('button', { name: /Potvrdit výdej|Vydat ze skladu/i }).click();

    await expect(balanceLocator).toContainText(String(beforeBalance - ISSUE_QTY));
    const latestMovement = page.getByTestId('wms-movement-log').locator('li, tr').first();
    await expect(latestMovement).toContainText(SYNTHETIC_FILE_NO);
    await expect(latestMovement).toContainText(SYNTHETIC_SKU);
    await expect(latestMovement).toContainText(SYNTHETIC_VAN);
    await krok(page, `Potvrďte výdej ${ISSUE_QTY} ks položky ${SYNTHETIC_SKU} ze skladu MAIN-101 na ${SYNTHETIC_VAN} a zkontrolujte aktualizovaný zůstatek i zapsaný skladový pohyb.`);
  });
});
