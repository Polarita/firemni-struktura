import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_DECISION_ID = 'DEC-2099-00001';

const CHAPTER = {
  id: '05-decisions-mutation-confirm',
  title: 'Schválení mutation_confirm ve frontě Decisions',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Otevření návrhu a potvrzení mutation_confirm ve frontě Decisions', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/decisions', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Decisions|Schvalovací fronta/i })).toBeVisible();
    const pendingItem = page.getByTestId(`decision-item-${SYNTHETIC_DECISION_ID}`);
    await expect(pendingItem).toContainText(/pending|ČEKÁ/i);
    await krok(page, 'Ve frontě Decisions zkontrolujte čekající návrhy s příznakem mutation_confirm určené ke schválení 1001.');

    await pendingItem.getByRole('button', { name: /mutation_confirm|Schválit/i }).click();
    await expect(page.getByTestId(`decision-status-${SYNTHETIC_DECISION_ID}`)).toContainText(/CONFIRMED|SCHVÁLENO/i);
    await krok(page, `Po potvrzení tlačítkem mutation_confirm se položka ${SYNTHETIC_DECISION_ID} přepne do stavu SCHVÁLENO.`);
  });
});
