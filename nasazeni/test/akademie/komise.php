<?php
// Volá vydani.php po ověření obou účastníků a jejich přístupu k osvědčení.
defined('MOODLE_INTERNAL') || die();
require_once $CFG->libdir . '/pdflib.php';
$data = json_decode(stream_get_contents(STDIN, 4096), true, 16, JSON_THROW_ON_ERROR);
if ($data['course'] !== (int)$course->id || $data['cm'] !== (int)$quizcm->id ||
        !preg_match('/^[0-9a-f]{64}$/D', $data['osvedceni'])) {
    throw new RuntimeException('Podklady komise neodpovídají cvičnému kurzu.');
}
foreach (['a' => 100, 'b' => 50] as $group => $expected) {
    $uid = (int)$DB->get_field('user', 'id', ['username' => 'test-akademie-' . $group,
        'auth' => 'nologin', 'mnethostid' => $CFG->mnet_localhost_id], MUST_EXIST);
    if ($data['znamky'][$group]['userid'] !== $uid || $data['znamky'][$group]['procent'] !== $expected) {
        throw new RuntimeException('Známka z REST nebo příjemce neodpovídá cvičné zkoušce.');
    }
}
$issue = $DB->get_record('customcert_issues', $criteria, '*', MUST_EXIST);
$result = $DB->get_record('offlinequiz_results', ['offlinequizid' => $quizcm->instance,
    'userid' => $recipient->id, 'status' => 'complete'], '*', MUST_EXIST);
if (!$result->timefinish || (int)$result->timefinish > (int)$issue->timecreated) {
    throw new RuntimeException('Vydání osvědčení musí následovat po vyhodnocení zkoušky.');
}
$group = $DB->get_record('offlinequiz_groups', ['id' => $result->offlinegroupid], '*', MUST_EXIST);
$groupQuestions = array_values($DB->get_records(
    'offlinequiz_group_questions',
    ['offlinequizid' => $quizcm->instance, 'offlinegroupid' => $group->id],
    'slot ASC, position ASC, id ASC'
));
if (!$groupQuestions) {
    throw new RuntimeException('Konkrétní zkušební arch nemá přiřazené žádné otázky.');
}
$archWeights = [];
$weightsSum = 0.0;
$isUnitWeightArch = true;
foreach ($groupQuestions as $gq) {
    $w = (float)$gq->maxmark;
    if ($w <= 0.0) {
        $qMark = $DB->get_field('question', 'defaultmark', ['id' => (int)$gq->questionid]);
        $w = (float)($qMark ?: 1.0);
    }
    if ($w <= 0.0) {
        throw new RuntimeException('Otázka v archu má neplatnou váhu (<= 0).');
    }
    $archWeights[] = round($w, 4);
    $weightsSum += $w;
    if (abs($w - 1.0) > 1e-6) {
        $isUnitWeightArch = false;
    }
}
$totalQuestions = count($archWeights);
if ($course->shortname !== 'POL-TEST-AKADEMIE' && $totalQuestions < 10) {
    throw new RuntimeException('Písemná část komisionální zkoušky musí obsahovat alespoň 10 otázek (zjištěno ' . $totalQuestions . ').');
}
$maxPoints = round($weightsSum, 4);
if ($maxPoints <= 0.0 || abs((float)$group->sumgrades - $maxPoints) > 0.01) {
    throw new RuntimeException('Součet vah otázek zkušebního archu neodpovídá maximu bodů v Moodle.');
}

// Ověř vazbu na neměnný (frozen) manifest konkrétního archu a explicitní varianty A/B.
$groupNumber = (int)$group->groupnumber;
if ($groupNumber !== 1 && $groupNumber !== 2) {
    throw new RuntimeException('Neplatná varianta zkušebního archu (očekáváno 1=A nebo 2=B, zjištěno ' . $groupNumber . ').');
}
$variantLetter = ($groupNumber === 2) ? 'B' : 'A';
if (isset($data['arch_varianta']) && trim((string)$data['arch_varianta']) !== '') {
    $reqVariant = strtoupper(trim((string)$data['arch_varianta']));
    if ($reqVariant !== $variantLetter) {
        throw new RuntimeException("Požadovaná varianta archu ({$reqVariant}) neodpovídá vyhodnocené skupině ({$variantLetter}).");
    }
}
$manifestVariantKey = ($variantLetter === 'B') ? 'variant_b' : 'variant_a';
$manifestVariantHashKey = ($variantLetter === 'B') ? 'variant_b_hash' : 'variant_a_hash';
$frozenManifestSha = null;
$frozenVariantHash = null;
$frozenManifestJson = (string)(get_config('polarita_akademie', 'offline_manifest_by_oq_' . (int)$quizcm->instance) ?: '');
if ($frozenManifestJson === '' && !empty($course->shortname)) {
    $frozenManifestJson = (string)(get_config('polarita_akademie', 'offline_manifest_json_' . (string)$course->shortname) ?: '');
}
if ($frozenManifestJson !== '') {
    $frozenManifest = json_decode($frozenManifestJson, true, 64, JSON_THROW_ON_ERROR);
    if (!is_array($frozenManifest) || empty($frozenManifest[$manifestVariantKey]) || !is_array($frozenManifest[$manifestVariantKey])) {
        throw new RuntimeException("Neměnný manifest archu neobsahuje platný seznam otázek pro variantu {$variantLetter}.");
    }
    $manifestRows = array_values($frozenManifest[$manifestVariantKey]);
    if (count($manifestRows) !== $totalQuestions) {
        throw new RuntimeException('Počet otázek v neměnném manifestu (' . count($manifestRows) . ') neodpovídá použitému zkušebnímu archu (' . $totalQuestions . ').');
    }
    foreach ($groupQuestions as $idx => $gq) {
        $mRow = $manifestRows[$idx] ?? null;
        if (!is_array($mRow) || (int)($mRow['questionid'] ?? 0) !== (int)$gq->questionid) {
            throw new RuntimeException('Neměnný manifest archu nesouhlasí s použitou verzí otázky na pozici ' . ($idx + 1) . '.');
        }
        $mWeight = round((float)($mRow['weight'] ?? 1.0), 4);
        if (abs($mWeight - $archWeights[$idx]) > 1e-6) {
            throw new RuntimeException('Váha otázky v manifestu nesouhlasí s použitým archem na pozici ' . ($idx + 1) . '.');
        }
    }
    $frozenManifestSha = trim((string)($frozenManifest['manifest_sha256'] ?? ''));
    $frozenVariantHash = trim((string)($frozenManifest[$manifestVariantHashKey] ?? ''));
    if ($frozenManifestSha === '') {
        throw new RuntimeException('Neměnný manifest archu postrádá povinný otisk manifest_sha256.');
    }
    if (isset($data['arch_manifest_sha256']) && trim((string)$data['arch_manifest_sha256']) !== ''
            && trim((string)$data['arch_manifest_sha256']) !== $frozenManifestSha) {
        throw new RuntimeException('Předaný otisk arch_manifest_sha256 neodpovídá neměnnému manifestu zkoušky.');
    }
    if (isset($data['arch_varianta_hash']) && trim((string)$data['arch_varianta_hash']) !== ''
            && $frozenVariantHash !== '' && trim((string)$data['arch_varianta_hash']) !== $frozenVariantHash) {
        throw new RuntimeException("Předaný otisk varianty {$variantLetter} neodpovídá neměnnému manifestu zkoušky.");
    }
}

$achievedPoints = round((float)$result->sumgrades, 4);
if ($achievedPoints < 0.0 || $achievedPoints > $maxPoints + 1e-6) {
    throw new RuntimeException('Dosažené body přesahují přípustný rozsah zkušebního archu.');
}
$correctCount = null;
if (!empty($result->usageid)) {
    $qaRows = $DB->get_records('question_attempts', ['questionusageid' => (int)$result->usageid], 'slot ASC');
    if (count($qaRows) === $totalQuestions) {
        $correctFromUsage = 0;
        $pointsFromUsage = 0.0;
        $idx = 0;
        foreach ($qaRows as $qa) {
            $steps = $DB->get_records(
                'question_attempt_steps',
                ['questionattemptid' => (int)$qa->id],
                'sequencenumber DESC',
                'id, fraction',
                0,
                1
            );
            $lastStep = $steps ? reset($steps) : null;
            $frac = ($lastStep && $lastStep->fraction !== null) ? (float)$lastStep->fraction : 0.0;
            $w = $archWeights[$idx];
            if ($frac >= 0.9999) {
                $correctFromUsage++;
            }
            $pointsFromUsage += ($frac * $w);
            $idx++;
        }
        if (abs($pointsFromUsage - $achievedPoints) <= 0.01) {
            $correctCount = $correctFromUsage;
        }
    }
}
if ($correctCount === null) {
    if ($isUnitWeightArch) {
        if (abs($achievedPoints - round($achievedPoints)) > 1e-6) {
            throw new RuntimeException('Jednobodový arch vyžaduje celočíselný počet dosažených bodů.');
        }
        $correctCount = (int)round($achievedPoints);
    } else {
        throw new RuntimeException('Vážený zkušební arch vyžaduje doložený počet správných odpovědí z konkrétního vyhodnocení.');
    }
}
if ($isUnitWeightArch && (abs($achievedPoints - (float)$correctCount) > 1e-6 || abs($maxPoints - (float)$totalQuestions) > 1e-6)) {
    throw new RuntimeException('Rozporný výsledek jednobodového archu: dosažené body neodpovídají počtu správných odpovědí.');
}
$computedPct = round(($achievedPoints / $maxPoints) * 100.0, 2);
if (abs($computedPct - (float)$data['znamky']['a']['procent']) > 0.05 || $computedPct < 80.0) {
    throw new RuntimeException('Vypočtené procento z dosažených bodů neodpovídá předanému výsledku.');
}
if (isset($data['ustni_vyhovujici'], $data['ustni_celkem'])) {
    $oralPass = (int)$data['ustni_vyhovujici'];
    $oralTotal = (int)$data['ustni_celkem'];
    if ($oralTotal <= 0 || $oralPass < 0 || $oralPass > $oralTotal) {
        throw new RuntimeException('Neplatné počty odpovědí ústní části zkoušky.');
    }
    $oralPct = ($oralPass / $oralTotal) * 100.0;
    if ($oralPct < 80.0) {
        throw new RuntimeException(sprintf('Ústní část zkoušky (%d/%d = %.2f %%) nedosáhla povinné hranice 80 %%.', $oralPass, $oralTotal, $oralPct));
    }
}
$exam = (new DateTimeImmutable('@' . $result->timefinish))->setTimezone(new DateTimeZone('Europe/Prague'));
$end = $exam->modify('+3 years');
if ($exam->format('m') !== $end->format('m')) {
    $end = $end->modify('-1 day');
}
$source = hash('sha256', $CFG->wwwroot . ':' . $issue->id . ':' . $issue->code);
$record = ['rezim' => 'TEST', 'druh' => 'elektrotechnik', 'zkouska' => (int)$result->id,
    'vydani' => $source, 'osvedceni_sha256' => $data['osvedceni'], 'osoba' => $recipient->username,
    'procent' => (int)round($computedPct), 'pisemna_body_dosazene' => $achievedPoints,
    'pisemna_body_max' => $maxPoints, 'spravne_odpovedi' => $correctCount,
    'celkem_otazek' => $totalQuestions, 'arch_varianta' => $variantLetter,
    'arch_rezim' => $isUnitWeightArch ? 'jednobodovy' : 'vazeny',
    'arch_vahy' => $archWeights, 'arch_manifest_sha256' => $frozenManifestSha,
    'arch_varianta_hash' => $frozenVariantHash,
    'provedeno' => $exam->format(DATE_ATOM),
    'platnost_do' => $end->format('Y-m-d'), 'komise' => ['TEST-PREDS-1001', 'TEST-CLEN-02', 'TEST-CLEN-03']];
$pdf = new pdf();
$pdf->setPrintHeader(false);
$pdf->setPrintFooter(false);
$pdf->SetMargins(20, 21, 20);
$pdf->SetTitle('Protokol cvičné zkoušky elektrotechnika');
$pdf->AddPage();
$pdf->SetFont('freesans', '', 11);
$pdf->Write(6, "Polarita s.r.o.   /   Akademie   /   VZOR TEST");
$pdf->Ln(14);
$pdf->SetFont('freesans', '', 20);
$pdf->MultiCell(0, 10, "Protokol cvičné zkoušky elektrotechnika", 0, 'L');
$pdf->Ln(5);
$pdf->SetFont('freesans', '', 11);
foreach (['Účastník' => 'TEST A', 'Kurz' => $course->shortname, 'Datum zkoušky' => $exam->format('d.m.Y'),
        'Výsledek Offline Quiz' => $record['procent'] . ' %', 'Konec cvičné platnosti' => $end->format('d.m.Y'),
        'Předseda cvičné komise' => $record['komise'][0], 'Další členové cvičné komise' => implode(', ', array_slice($record['komise'], 1))]
        as $label => $value) {
    $pdf->MultiCell(0, 8, "$label: $value", 0, 'L');
}
$pdf->Ln(5);
$pdf->MultiCell(0, 7, 'SHA-256 vydaného osvědčení', 0, 'L');
$pdf->SetFont('freesans', '', 9);
$pdf->MultiCell(0, 6, $record['osvedceni_sha256'], 0, 'L');
$pdf->Ln(6);
$pdf->SetFont('freesans', '', 10);
$pdf->MultiCell(0, 7, 'Podpis zkoušené osoby: ____________________________', 0, 'L');
$pdf->Ln(3);
$pdf->MultiCell(0, 7, 'Instalační zkouška s fiktivním účastníkem a tříčlennou komisí. Dokument je určen k ověření místní testovací pečeti.', 0, 'L');
echo json_encode(['udaje' => $record, 'pdf' => base64_encode($pdf->Output('', 'S'))], JSON_THROW_ON_ERROR);
