<?php
/**
 * Idempotentni provisioning kurzu Elektro Akademie Polarita pro Moodle 5.3.1.
 *
 * Spousteni v kontejneru Akademie jako www-data:
 *   php8.4 /etc/polarita-akademie/akademie-napln-kurzy.php /etc/polarita-akademie/akademie-kurzy-data.json
 */

if (PHP_SAPI !== 'cli') {
    fwrite(STDERR, "Tento skript lze spoustet pouze z CLI.\n");
    exit(1);
}

$jsonPath = $argv[1] ?? '/etc/polarita-akademie/akademie-kurzy-data.json';
if (!is_file($jsonPath) || !is_readable($jsonPath)) {
    fwrite(STDERR, "Soubor s daty kurzu neexistuje nebo neni citelny: {$jsonPath}\n");
    exit(1);
}

$payload = json_decode((string)file_get_contents($jsonPath), true, 512, JSON_THROW_ON_ERROR);
if (!isset($payload['question_categories'], $payload['courses'])
        || !is_array($payload['question_categories'])
        || !is_array($payload['courses'])) {
    fwrite(STDERR, "Neplatna struktura JSON souboru: chybi question_categories nebo courses.\n");
    exit(1);
}

define('CLI_SCRIPT', true);
require '/opt/polarita-akademie/current/config.php';
require_once $CFG->dirroot . '/course/lib.php';
require_once $CFG->dirroot . '/course/modlib.php';
require_once $CFG->libdir . '/gradelib.php';
require_once $CFG->libdir . '/questionlib.php';
require_once $CFG->dirroot . '/question/engine/bank.php';
require_once $CFG->libdir . '/resourcelib.php';
require_once $CFG->libdir . '/completionlib.php';
require_once $CFG->dirroot . '/mod/quiz/lib.php';
require_once $CFG->dirroot . '/mod/quiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/lib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/pdflib.php';

use mod_customcert\service\element_factory;
use mod_customcert\service\element_layout;
use mod_customcert\service\element_repository;
use mod_customcert\service\page_repository;
use mod_customcert\service\persistence_helper;

/**
 * Nastavi globalni parametry Moodle, hlavni stranku a skryje cvicny testovaci kurz.
 */
function polarita_configure_site(): void {
    global $CFG, $DB;

    set_config('enablecompletion', 1);
    set_config('enableavailability', 1);
    set_config('forcelogin', 0);

    $enrolEnabled = array_values(array_filter(
        array_map('trim', explode(',', (string)($CFG->enrol_plugins_enabled ?? '')))
    ));
    foreach (['manual', 'self'] as $pluginName) {
        if (!in_array($pluginName, $enrolEnabled, true)) {
            $enrolEnabled[] = $pluginName;
        }
    }
    set_config('enrol_plugins_enabled', implode(',', $enrolEnabled));
    \core_plugin_manager::reset_caches();

    set_config('frontpage', '6');
    set_config('frontpageloggedin', '6,0');

    $siteSummary = <<<'HTML'
<div class="polarita-akademie-intro">
  <p>Vítejte ve vzdělávacím portálu <strong>Elektro Akademie Polarita</strong> společnosti <strong>Polarita s.r.o.</strong></p>
  <p>Akademie poskytuje odbornou teoretickou přípravu, online přezkoušení a podklady k prezenčním komisionálním zkouškám v těchto čtyřech programech:</p>
  <ul>
    <li><strong>Školení osob poučených v elektrotechnice</strong> (<code>AKAD-POUCENA</code>) – 100 % online vstupní i periodické školení bezpečnosti práce a první pomoci.</li>
    <li><strong>Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení</strong> (<code>AKAD-E2A-ELEKTRO</code>) – online studium a test + prezenční zkouška před 3člennou komisí.</li>
    <li><strong>Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení</strong> (<code>AKAD-E2A-VEDOUCI</code>) – online příprava pro řízení činností a provozu EZ + prezenční zkouška před komisí.</li>
    <li><strong>Zkušební trenažér revizního technika (TIČR)</strong> (<code>AKAD-TRENAZER-RT</code>) – 100 % online neomezený zkušební trenažér pro přípravu ke zkoušce u TIČR.</li>
  </ul>
  <p><a class="btn btn-primary" href="https://www.polarita.cz/akademie/">Vybrat kurz</a></p>
</div>
HTML;

    $authInstructions = <<<'HTML'
<div class="polarita-login-navod">
  <h4>První návštěva Akademie Polarita?</h4>
  <p>Přístup do kurzů získáte zakoupením vybraného programu v e-shopu Polarita. Přihlašovací údaje a přímý odkaz do vašeho kurzu vám dorazí e-mailem po potvrzení úhrady.</p>
  <p><a class="btn btn-primary" href="https://www.polarita.cz/akademie/">Ještě nemám kurz – vybrat kurz</a></p>
  <hr />
  <p><small><strong>Přihlášení pro zaměstnance:</strong> Tlačítko přihlášení přes <em>Ředitelství Polarity</em> (OIDC) je určeno výhradně pro zaměstnance a lektory společnosti Polarita s.r.o. Externí účastníci kurzů se přihlašují e-mailem a heslem ve formuláři.</small></p>
  <p><small>Nedorazil vám přístupový e-mail? Kontaktujte podporu Akademie na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a> a uveďte číslo své objednávky.</small></p>
</div>
HTML;
    set_config('auth_instructions', $authInstructions);

    $site = $DB->get_record('course', ['id' => SITEID], '*', MUST_EXIST);
    $site->fullname = 'Elektro Akademie Polarita';
    $site->shortname = 'Akademie Polarita';
    $site->summary = $siteSummary;
    $site->summaryformat = FORMAT_HTML;
    $site->timemodified = time();
    $DB->update_record('course', $site);
    rebuild_course_cache((int)SITEID, true);

    $testCourse = $DB->get_record('course', ['shortname' => 'POL-TEST-AKADEMIE']);
    if ($testCourse && (int)$testCourse->visible !== 0) {
        update_course((object)[
            'id' => $testCourse->id,
            'visible' => 0,
        ]);
    }
}

/**
 * Idempotentne vytvori nebo aktualizuje kurz podle shortname a pripravi sekce.
 */
function polarita_ensure_course(array $courseData): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $existing = $DB->get_record('course', ['shortname' => $shortname]);

    $record = (object)[
        'idnumber' => $shortname,
        'shortname' => $shortname,
        'fullname' => (string)$courseData['name'],
        'summary' => (string)($courseData['summary'] ?? ''),
        'summaryformat' => FORMAT_PLAIN,
        'format' => 'topics',
        'enablecompletion' => 1,
        'visible' => 1,
        'showgrades' => 1,
    ];

    if (!$existing) {
        $record->category = core_course_category::get_default()->id;
        $record->numsections = 3;
        $course = create_course($record);
    } else {
        $record->id = $existing->id;
        $record->category = $existing->category;
        update_course($record);
        $course = $DB->get_record('course', ['id' => $existing->id], '*', MUST_EXIST);
    }

    course_create_sections_if_missing($course, [0, 1, 2, 3]);
    $sectionNames = [
        1 => 'Studijní materiály',
        2 => 'Ověření znalostí',
        3 => 'Osvědčení',
    ];
    foreach ($sectionNames as $secNum => $secTitle) {
        $sec = $DB->get_record('course_sections', ['course' => $course->id, 'section' => $secNum]);
        if ($sec && (string)$sec->name !== $secTitle) {
            course_update_section($course, $sec, ['name' => $secTitle]);
        }
    }

    return $course;
}

/**
 * Nastavi v kurzu enrol_manual (enabled) a enrol_self (enabled, klic, role student).
 */
function polarita_ensure_enrolments(stdClass $course, string $enrolKey, int $studentRoleId): void {
    global $DB;

    $manualPlugin = enrol_get_plugin('manual');
    if (!$manualPlugin) {
        throw new RuntimeException('Chybi plugin enrol_manual.');
    }
    $manualInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'manual']);
    if (!$manualInstance) {
        $manualId = $manualPlugin->add_default_instance($course);
        if (!$manualId) {
            $manualPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
            ]);
        }
    } elseif ((int)$manualInstance->status !== ENROL_INSTANCE_ENABLED) {
        $manualPlugin->update_status($manualInstance, ENROL_INSTANCE_ENABLED);
    }

    $selfPlugin = enrol_get_plugin('self');
    if (!$selfPlugin) {
        throw new RuntimeException('Chybi plugin enrol_self.');
    }
    $selfInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'self']);
    if (!$selfInstance) {
        $selfId = $selfPlugin->add_default_instance($course);
        if (!$selfId) {
            $selfId = $selfPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
                'password' => $enrolKey,
                'customint6' => 1,
            ]);
        }
        $selfInstance = $DB->get_record('enrol', ['id' => $selfId], '*', MUST_EXIST);
    }

    $update = clone $selfInstance;
    $update->status = ENROL_INSTANCE_ENABLED;
    $update->roleid = $studentRoleId;
    $update->password = $enrolKey;
    $update->customint6 = 1;
    $selfPlugin->update_instance($selfInstance, $update);
}

/**
 * Idempotentne vytvori nebo aktualizuje modul v kurzu podle cm.idnumber.
 */
function polarita_upsert_module(stdClass $course, string $type, string $idnumber, string $name, array $options = []): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if (!$existing) {
        $data = (object)($options + [
            'course' => $course->id,
            'section' => 0,
            'visible' => 1,
            'modulename' => $type,
            'cmidnumber' => $idnumber,
            'name' => $name,
            'introeditor' => ['text' => '', 'format' => FORMAT_HTML, 'itemid' => 0],
        ]);
        $created = create_module($data);
        return get_coursemodule_from_id($type, $created->coursemodule, $course->id, false, MUST_EXIST);
    }

    $cm = get_coursemodule_from_id($type, $existing->id, $course->id, false, MUST_EXIST);
    list($cm, $context, $module, $data, $cw) = get_moduleinfo_data($cm, $course);
    foreach ($options as $field => $value) {
        $data->$field = $value;
    }
    $data->name = $name;
    $data->cmidnumber = $idnumber;
    if (!isset($options['visible'])) {
        $data->visible = $cm->visible;
    }
    update_moduleinfo($cm, $data, $course);

    return get_coursemodule_from_id($type, $cm->id, $course->id, false, MUST_EXIST);
}

/**
 * Idempotentne najde nebo vytvori modul qbank (bez zbytecneho preukladani).
 */
function polarita_ensure_qbank(stdClass $course, string $idnumber, string $name): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if ($existing) {
        return get_coursemodule_from_id('qbank', $existing->id, $course->id, false, MUST_EXIST);
    }
    return polarita_upsert_module($course, 'qbank', $idnumber, $name, [
        'section' => 0,
        'visible' => 0,
    ]);
}

/**
 * Idempotentne naimportuje otazky ze vsech pozadovanych kategorii do kurzove mod_qbank.
 *
 * @return array{imported: int, total: int, by_category: array<string, list<array{entryid: int, questionid: int, code: string}>>}
 */
function polarita_import_questions(stdClass $bankCm, array $categoryCodes, array $categoriesByCode): array {
    global $DB;

    $bankContext = context_module::instance($bankCm->id);
    $defaultCat = question_get_default_category($bankContext->id, true);
    $imported = 0;
    $total = 0;
    $byCategory = [];

    $editor = static fn(string $html): array => ['text' => $html, 'format' => FORMAT_HTML];
    $empty = $editor('');
    $toHtml = static fn(string $plain): string => '<p>' . htmlspecialchars($plain, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</p>';

    foreach ($categoryCodes as $catCode) {
        if (!isset($categoriesByCode[$catCode])) {
            throw new RuntimeException("Neznama kategorie otazek: {$catCode}");
        }
        $catData = $categoriesByCode[$catCode];

        $qcat = $DB->get_record('question_categories', [
            'contextid' => $bankContext->id,
            'idnumber' => $catCode,
        ]);
        if (!$qcat) {
            $qcat = (object)[
                'name' => (string)$catData['name'],
                'contextid' => $bankContext->id,
                'info' => '',
                'infoformat' => FORMAT_HTML,
                'stamp' => make_unique_id_code(),
                'parent' => $defaultCat->parent,
                'sortorder' => 999,
                'idnumber' => $catCode,
            ];
            $qcat->id = $DB->insert_record('question_categories', $qcat);
        }

        $byCategory[$catCode] = [];
        foreach ($catData['questions'] as $q) {
            $qCode = (string)$q['code'];
            $entry = $DB->get_record_sql(
                "SELECT qbe.id
                   FROM {question_bank_entries} qbe
                   JOIN {question_categories} qc ON qc.id = qbe.questioncategoryid
                  WHERE qc.contextid = :contextid AND qbe.idnumber = :idnumber",
                ['contextid' => $bankContext->id, 'idnumber' => $qCode]
            );

            if ($entry) {
                $versions = $DB->get_records(
                    'question_versions',
                    ['questionbankentryid' => $entry->id, 'status' => 'ready'],
                    'version DESC',
                    '*',
                    0,
                    1
                );
                if (!$versions) {
                    throw new RuntimeException('Chybi dostupna verze otazky ' . $qCode);
                }
                $qid = (int)reset($versions)->questionid;
                $entryId = (int)$entry->id;
            } else {
                $answersEditor = [];
                $feedbacksEditor = [];
                $fractions = [];
                foreach ($q['answers'] as $ans) {
                    $answersEditor[] = $editor($toHtml((string)$ans['text']));
                    $feedbacksEditor[] = $editor($toHtml((string)($ans['feedback'] ?? '')));
                    $fractions[] = (float)$ans['fraction'];
                }

                $form = (object)[
                    'category' => (string)$qcat->id,
                    'name' => (string)$q['name'],
                    'idnumber' => $qCode,
                    'defaultmark' => 1,
                    'questiontext' => $editor($toHtml((string)$q['text'])),
                    'generalfeedback' => $empty,
                    'single' => 1,
                    'shuffleanswers' => 1,
                    'answernumbering' => 'abc',
                    'answer' => $answersEditor,
                    'feedback' => $feedbacksEditor,
                    'fraction' => $fractions,
                    'correctfeedback' => $empty,
                    'partiallycorrectfeedback' => $empty,
                    'incorrectfeedback' => $empty,
                ];
                $saved = question_bank::get_qtype('multichoice')->save_question(
                    (object)['qtype' => 'multichoice'],
                    $form
                );
                $qid = (int)$saved->id;
                $entryId = (int)$DB->get_field(
                    'question_versions',
                    'questionbankentryid',
                    ['questionid' => $qid],
                    MUST_EXIST
                );
                $imported++;
            }

            $total++;
            $byCategory[$catCode][] = [
                'entryid' => $entryId,
                'questionid' => $qid,
                'code' => $qCode,
            ];
        }
    }

    return [
        'imported' => $imported,
        'total' => $total,
        'by_category' => $byCategory,
    ];
}

/**
 * Rovnomerne (round-robin) vybere zadany pocet otazek napric kategoriemi.
 *
 * @return list<array{entryid: int, questionid: int, code: string}>
 */
function polarita_select_questions_balanced(array $categoryCodes, array $byCategory, int $targetCount): array {
    $selected = [];
    $seenEntries = [];
    $queues = [];
    foreach ($categoryCodes as $catCode) {
        $queues[] = array_values($byCategory[$catCode] ?? []);
    }

    $round = 0;
    while (count($selected) < $targetCount) {
        $addedInRound = false;
        foreach ($queues as $list) {
            if (isset($list[$round])) {
                $item = $list[$round];
                if (!isset($seenEntries[$item['entryid']])) {
                    $selected[] = $item;
                    $seenEntries[$item['entryid']] = true;
                    $addedInRound = true;
                    if (count($selected) >= $targetCount) {
                        break 2;
                    }
                }
            }
        }
        if (!$addedInRound) {
            break;
        }
        $round++;
    }

    if (count($selected) < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', nalezeno ' . count($selected)
        );
    }

    return $selected;
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_page lekce a vrati jejich course_modules.
 *
 * @return list<stdClass>
 */
function polarita_ensure_lessons(stdClass $course, string $shortname, array $modules): array {
    $lessonCms = [];
    foreach (array_values($modules) as $index => $mod) {
        $idx = $index + 1;
        $cmIdnumber = "{$shortname}-MOD-{$idx}";
        $html = (string)$mod['content_html'];
        $lessonCms[] = polarita_upsert_module($course, 'page', $cmIdnumber, (string)$mod['name'], [
            'section' => 1,
            'visible' => 1,
            'display' => RESOURCELIB_DISPLAY_AUTO,
            'printintro' => 0,
            'printlastmodified' => 0,
            'contentformat' => FORMAT_HTML,
            'content' => $html,
            'page' => ['text' => $html, 'format' => FORMAT_HTML, 'itemid' => 0],
            'completion' => 2,
            'completionview' => 1,
        ]);
    }
    return $lessonCms;
}

/**
 * Sestavi uvodni pruvodce kurzem (nazev, osnova, tlacitka "Zacit prvni lekci" a "Pokracovat").
 */
function polarita_build_course_intro_html(stdClass $course, array $courseData, array $lessonCms): string {
    $esc = static fn(string $text): string => htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $courseName = $esc((string)$courseData['name']);
    $courseSummary = $esc((string)($courseData['summary'] ?? ''));
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);
    $quizData = $courseData['quiz'] ?? [];
    $qCount = (int)($quizData['question_count'] ?? 0);
    $timeLimit = (int)($quizData['time_limit_minutes'] ?? 0);
    $passingPct = (int)round((float)($quizData['passing_grade_pct'] ?? 80));
    $attempts = (int)($quizData['attempts_allowed'] ?? 0);
    $attemptsText = $attempts > 0 ? "maximálně {$attempts} pokusy" : 'neomezený počet pokusů';

    $firstLessonUrl = '#section-1';
    if (!empty($lessonCms)) {
        $firstLessonUrl = '/mod/page/view.php?id=' . (int)$lessonCms[0]->id;
    }

    $syllabusItems = '';
    foreach (array_values($courseData['modules'] ?? []) as $idx => $mod) {
        $num = $idx + 1;
        $modName = $esc((string)($mod['name'] ?? "Lekce {$num}"));
        $syllabusItems .= "<li><strong>Lekce {$num}:</strong> {$modName}</li>\n";
    }
    $syllabusItems .= "<li><strong>Online test:</strong> {$qCount} otázek, časový limit {$timeLimit} minut, hranice úspěchu {$passingPct} %, {$attemptsText}.</li>\n";
    if ($requiresInPerson) {
        $syllabusItems .= "<li><strong>Potvrzení online přípravy a výběr termínu:</strong> po úspěšném online testu (&ge; {$passingPct} %) se odemkne potvrzení o online přípravě a pokyn k výběru termínu prezenční zkoušky.</li>\n";
        $syllabusItems .= "<li><strong>Prezenční komisionální zkouška a konečný doklad:</strong> písemný test (arch A/B) a ústní přezkoušení před 3člennou komisí; konečný doklad o složení zkoušky se zpřístupní výhradně až po vyhovující prezenční zkoušce.</li>\n";
    } else {
        $certTitle = $esc((string)($courseData['certificate_title'] ?? 'Osvědčení'));
        $syllabusItems .= "<li><strong>Výstup kurzu:</strong> {$certTitle} (zpřístupní se po splnění online testu na alespoň {$passingPct} %).</li>\n";
    }

    return <<<HTML
<div class="polarita-kurz-uvod">
  <h3>{$courseName}</h3>
  <p>{$courseSummary}</p>
  <p class="polarita-kurz-akce">
    <a class="btn btn-primary" href="{$firstLessonUrl}">Začít první lekci</a>
    <a class="btn btn-secondary" href="#section-1">Pokračovat</a>
  </p>
  <p><small>Při prvním vstupu zvolte <strong>Začít první lekci</strong>. Při návratu ke studiu zvolte <strong>Pokračovat</strong> — splněné lekce jsou označeny jako dokončené a navážete přímo na zbývající části.</small></p>
  <h4>Osnova kurzu</h4>
  <ol>
{$syllabusItems}  </ol>
  <p><small>Potřebujete poradit s postupem nebo termínem zkoušky? Kontaktujte podporu Akademie Polarita: <a href="tel:+420217217314">+420 217 217 314</a> · <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</small></p>
</div>
HTML;
}

/**
 * Nastavi pruvodni texty sekci kurzu (sekce 0: nazev, osnova, "Zacit prvni lekci" / "Pokracovat").
 */
function polarita_ensure_course_guidance(stdClass $course, array $courseData, array $lessonCms): void {
    global $DB;

    $introHtml = polarita_build_course_intro_html($course, $courseData, $lessonCms);
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $sectionMeta = [
        0 => [
            'name' => 'Přehled a osnova kurzu',
            'summary' => $introHtml,
        ],
        1 => [
            'name' => 'Studijní materiály',
            'summary' => '<p>Projděte postupně všechny studijní lekce níže. Každá lekce se po zobrazení označí jako splněná a odemkne závěrečný online test.</p>',
        ],
        2 => [
            'name' => 'Ověření znalostí',
            'summary' => $requiresInPerson
                ? '<p>Nejprve dokončete všechny studijní lekce a složte online test (min. 80 %). Následuje prezenční komisionální zkouška před 3člennou komisí.</p>'
                : '<p>Po projití studijních lekcí spusťte online test. Podmínkou úspěšného splnění je dosažení alespoň 80 %.</p>',
        ],
        3 => [
            'name' => 'Osvědčení',
            'summary' => $requiresInPerson
                ? '<p>Po úspěšném online testu (&ge; 80 %) se odemkne <strong>Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky</strong>. Konečný <strong>Doklad o složení zkoušky</strong> se zpřístupní výhradně až po zaznamenání vyhovující prezenční komisionální zkoušky.</p>'
                : '<p>Po úspěšném splnění online testu (&ge; 80 %) je zde připraveno potvrzení / osvědčení o absolvování programu.</p>',
        ],
    ];

    foreach ($sectionMeta as $secNum => $meta) {
        $sec = $DB->get_record('course_sections', ['course' => $course->id, 'section' => $secNum]);
        if ($sec) {
            course_update_section($course, $sec, [
                'name' => $meta['name'],
                'summary' => $meta['summary'],
                'summaryformat' => FORMAT_HTML,
            ]);
        }
    }
}

/**
 * Sestavi srozumitelne zadani pred spustenim online testu (pocet otazek, cas, hranice, pokusy, oprava, podpora).
 */
function polarita_build_quiz_intro_html(array $courseData): string {
    $quizData = $courseData['quiz'];
    $qCount = (int)$quizData['question_count'];
    $timeLimit = (int)$quizData['time_limit_minutes'];
    $passingPct = (int)round((float)$quizData['passing_grade_pct']);
    $attempts = (int)$quizData['attempts_allowed'];
    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $attemptsLabel = $attempts > 0 ? "maximálně {$attempts} pokusy" : 'neomezený počet pokusů';
    $prereqLine = $isTrenazer
        ? '<li><strong>Zpětná vazba:</strong> Cvičný režim s okamžitým vyhodnocením odpovědí pro přípravu na zkoušku u TIČR.</li>'
        : '<li><strong>Podmínka spuštění:</strong> Nejprve zobrazte a projděte všechny studijní lekce v sekci <em>Studijní materiály</em>.</li>';

    if ($attempts === 2) {
        $retryBlock = <<<HTML
  <p><strong>Postup při neúspěchu:</strong></p>
  <ul>
    <li><strong>Po neúspěšném 1. pokusu:</strong> Využijte <strong>opravný 2. pokus</strong> — doporučujeme si nejprve zopakovat příslušné lekce ve studijních materiálech. Počet zbývajících pokusů vidíte přímo pod tímto zadáním.</li>
    <li><strong>Po vyčerpání obou pokusů:</strong> Kontaktujte podporu Akademie Polarita pro domluvení nového termínu na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte číslo objednávky a e-mail účastníka).</li>
  </ul>
HTML;
    } elseif ($attempts > 2) {
        $retryBlock = <<<HTML
  <p><strong>Postup při neúspěchu:</strong></p>
  <ul>
    <li><strong>Po neúspěšném pokusu:</strong> Využijte další opravný pokus (celkem máte {$attempts} pokusy; zbývající pokusy jsou zobrazeny níže).</li>
    <li><strong>Po vyčerpání všech pokusů:</strong> Kontaktujte podporu Akademie Polarita pro nový termín na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</li>
  </ul>
HTML;
    } else {
        $retryBlock = '<p><strong>Opakování:</strong> Trenažér nabízí neomezený počet pokusů. V případě technických dotazů kontaktujte podporu na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</p>';
    }

    $outcomeNote = $requiresInPerson
        ? '<p><strong>Co odemkne úspěšný online test (&ge; ' . $passingPct . ' %):</strong> Úspěšný online test odemkne <strong>Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky</strong>. Samotný online test neodemkne konečný doklad o složení zkoušky — ten se zpřístupní výhradně až po vyhovující prezenční komisionální zkoušce.</p>'
        : '<p><strong>Výsledek:</strong> Po dosažení alespoň ' . $passingPct . ' % se zpřístupní výstupní potvrzení v sekci <em>Osvědčení</em>.</p>';

    return <<<HTML
<div class="polarita-test-pokyny">
  <p><strong>Parametry online testu:</strong></p>
  <ul>
    <li><strong>Rozsah a čas:</strong> {$qCount} otázek, časový limit {$timeLimit} minut.</li>
    <li><strong>Hranice úspěchu a pokusy:</strong> hranice úspěchu {$passingPct} %, {$attemptsLabel} (zbývající pokusy jsou uvedeny přímo níže).</li>
    {$prereqLine}
  </ul>
{$retryBlock}
{$outcomeNote}
</div>
HTML;
}

/**
 * Idempotentne vytvori nebo aktualizuje online test (mod_quiz), naplni sloty bez duplicit a nastavi gradepass i dostupnost po lekcich.
 */
function polarita_ensure_quiz(stdClass $course, array $courseData, array $byCategory, array $lessonCms = []): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $quizData = $courseData['quiz'];
    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    $behaviour = $isTrenazer ? 'immediatefeedback' : 'deferredfeedback';
    $passingPct = (float)$quizData['passing_grade_pct'];
    $quizIntroHtml = polarita_build_quiz_intro_html($courseData);

    $quizAvailability = null;
    if (!$isTrenazer && !empty($lessonCms)) {
        $lessonConditions = [];
        $lessonShowc = [];
        foreach ($lessonCms as $lessonCm) {
            $lessonConditions[] = [
                'type' => 'completion',
                'cm' => (int)$lessonCm->id,
                'e' => 1,
            ];
            $lessonShowc[] = true;
        }
        $quizAvailability = [
            'op' => '&',
            'c' => $lessonConditions,
            'showc' => $lessonShowc,
        ];
    }

    $quizOptions = [
        'section' => 2,
        'visible' => 1,
        'introeditor' => ['text' => $quizIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
        'showdescription' => 1,
        'timeopen' => 0,
        'timeclose' => 0,
        'timelimit' => (int)$quizData['time_limit_minutes'] * 60,
        'overduehandling' => 'autosubmit',
        'graceperiod' => 0,
        'attempts' => (int)$quizData['attempts_allowed'],
        'grademethod' => QUIZ_GRADEHIGHEST,
        'decimalpoints' => 2,
        'questiondecimalpoints' => -1,
        'questionsperpage' => 1,
        'navmethod' => 'free',
        'shuffleanswers' => 1,
        'preferredbehaviour' => $behaviour,
        'grade' => 100.0,
        'gradepass' => $passingPct,
        'quizpassword' => '',
        'subnet' => '',
        'browsersecurity' => '-',
        'completion' => 2,
        'completionusegrade' => 1,
        'completionpassgrade' => 1,
        // Review options pro quiz_process_options().
        'attemptduring' => $isTrenazer ? 1 : 0,
        'correctnessduring' => $isTrenazer ? 1 : 0,
        'marksduring' => $isTrenazer ? 1 : 0,
        'specificfeedbackduring' => $isTrenazer ? 1 : 0,
        'generalfeedbackduring' => $isTrenazer ? 1 : 0,
        'rightanswerduring' => $isTrenazer ? 1 : 0,
        'overallfeedbackduring' => 0,
        'attemptimmediately' => 1,
        'correctnessimmediately' => 1,
        'marksimmediately' => 1,
        'specificfeedbackimmediately' => 1,
        'generalfeedbackimmediately' => 1,
        'rightanswerimmediately' => $isTrenazer ? 1 : 0,
        'overallfeedbackimmediately' => 1,
        'attemptopen' => 1,
        'correctnessopen' => 1,
        'marksopen' => 1,
        'specificfeedbackopen' => 1,
        'generalfeedbackopen' => 1,
        'rightansweropen' => $isTrenazer ? 1 : 0,
        'overallfeedbackopen' => 1,
        'attemptclosed' => 1,
        'correctnessclosed' => 1,
        'marksclosed' => 1,
        'specificfeedbackclosed' => 1,
        'generalfeedbackclosed' => 1,
        'rightanswerclosed' => $isTrenazer ? 1 : 0,
        'overallfeedbackclosed' => 1,
    ];
    if ($quizAvailability !== null) {
        $quizOptions['availabilityconditionsjson'] = json_encode($quizAvailability, JSON_THROW_ON_ERROR);
    }

    $cm = polarita_upsert_module($course, 'quiz', "{$shortname}-QUIZ", (string)$quizData['name'], $quizOptions);
    if ($quizAvailability !== null && json_decode($cm->availability ?? 'null', true) != $quizAvailability) {
        throw new RuntimeException("Online test {$shortname}-QUIZ nema nastavenou podminku predchoziho splneni vsech lekci.");
    }
    $quiz = $DB->get_record('quiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = $cm->id;

    // Zkontroluj existujici sloty v quiz_slots + question_references pred pridanim.
    $existingSlots = $DB->get_records_sql(
        "SELECT qs.id, qs.slot, qr.questionbankentryid
           FROM {quiz_slots} qs
           LEFT JOIN {question_references} qr
             ON qr.itemid = qs.id AND qr.component = 'mod_quiz' AND qr.questionarea = 'slot'
          WHERE qs.quizid = :quizid
          ORDER BY qs.slot ASC",
        ['quizid' => $quiz->id]
    );

    $existingEntries = [];
    foreach ($existingSlots as $slotRow) {
        if (!empty($slotRow->questionbankentryid)) {
            $existingEntries[(int)$slotRow->questionbankentryid] = true;
        }
    }

    $currentCount = count($existingSlots);
    $targetCount = (int)$quizData['question_count'];
    $addedAny = false;

    if ($currentCount < $targetCount) {
        $candidates = polarita_select_questions_balanced($quizData['categories'], $byCategory, $targetCount);
        foreach ($candidates as $item) {
            if ($currentCount >= $targetCount) {
                break;
            }
            if (isset($existingEntries[$item['entryid']])) {
                continue;
            }
            if (quiz_add_quiz_question($item['questionid'], $quiz) !== false) {
                $existingEntries[$item['entryid']] = true;
                $currentCount++;
                $addedAny = true;
            }
        }
    }

    if ($addedAny) {
        quiz_delete_previews($quiz);
    }

    $quizObj = \mod_quiz\quiz_settings::create((int)$quiz->id);
    $calculator = $quizObj->get_grade_calculator();
    $calculator->recompute_quiz_sumgrades();
    $calculator->update_quiz_maximum_grade(100.0);

    $gradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ]);
    if ($gradeItem) {
        $changed = false;
        if ((float)$gradeItem->grademax !== 100.0) {
            $gradeItem->grademax = 100.0;
            $changed = true;
        }
        if ((float)$gradeItem->gradepass !== $passingPct) {
            $gradeItem->gradepass = $passingPct;
            $changed = true;
        }
        if ($changed) {
            $gradeItem->update();
        }
    }

    return $DB->get_record('quiz', ['id' => $quiz->id], '*', MUST_EXIST);
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_offlinequiz (2 skupiny A/B, PDF archy, grade_item a completion).
 */
function polarita_ensure_offlinequiz(stdClass $course, string $shortname, array $offlineData, array $byCategory, float $passingPct = 80.0): stdClass {
    global $DB;

    $cmIdnumber = "{$shortname}-OFFLINE";
    $existingCm = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $cmIdnumber]);
    $passingInt = (int)round($passingPct);
    $offlineIntroHtml = <<<HTML
<div class="polarita-prezencni-pokyny">
  <p><strong>Prezenční komisionální zkouška:</strong> Součástí programu je prezenční písemný test (arch A/B) a ústní přezkoušení před 3člennou zkušební komisí Polarita s.r.o.</p>
  <p>Podmínkou splnění prezenční části je dosažení alespoň <strong>{$passingInt} %</strong> a vyhovující výsledek komisionální zkoušky. Výsledek do Moodle zaznamenává pověřený člen zkušební komise.</p>
</div>
HTML;

    if (!$existingCm) {
        $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
            'section' => 2,
            'visible' => 1,
            'introeditor' => ['text' => $offlineIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
            'showdescription' => 1,
            'groupmode' => NOGROUPS,
            'numgroups' => 2,
            'grade' => 100.0,
            'gradepass' => $passingPct,
            'completion' => 2,
            'completionusegrade' => 1,
            'completionpassgrade' => 1,
            'pdfintro' => '',
            'timeopen' => 0,
            'timeclose' => 0,
            'time' => 0,
            'decimalpoints' => 2,
            'questionsperpage' => 0,
            'shufflequestions' => 0,
            'shuffleanswers' => 0,
            'papergray' => 670,
            'fontsize' => 10,
            'fileformat' => 0,
            'pdffont' => 'freesans',
            'participantsusage' => 1,
        ]);
    } else {
        $cm = get_coursemodule_from_id('offlinequiz', $existingCm->id, $course->id, false, MUST_EXIST);
        $existingQuiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
        if (!$existingQuiz->docscreated) {
            $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
                'section' => 2,
                'visible' => 1,
                'introeditor' => ['text' => $offlineIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
                'showdescription' => 1,
                'groupmode' => NOGROUPS,
                'numgroups' => 2,
                'grade' => 100.0,
                'gradepass' => $passingPct,
                'completion' => 2,
                'completionusegrade' => 1,
                'completionpassgrade' => 1,
            ]);
        } else {
            $updatedFields = false;
            if ($existingQuiz->name !== (string)$offlineData['name']) {
                $DB->set_field('offlinequiz', 'name', (string)$offlineData['name'], ['id' => $existingQuiz->id]);
                $updatedFields = true;
            }
            if ((string)$existingQuiz->intro !== $offlineIntroHtml || (int)$existingQuiz->introformat !== FORMAT_HTML) {
                $DB->set_field('offlinequiz', 'intro', $offlineIntroHtml, ['id' => $existingQuiz->id]);
                $DB->set_field('offlinequiz', 'introformat', FORMAT_HTML, ['id' => $existingQuiz->id]);
                $updatedFields = true;
            }
            if ((int)$cm->showdescription !== 1) {
                $DB->set_field('course_modules', 'showdescription', 1, ['id' => $cm->id]);
                $updatedFields = true;
            }
            if ((int)$cm->completion !== 2 || (int)($cm->completiongradeitemnumber ?? -1) !== 0 || (int)($cm->completionpassgrade ?? 0) !== 1) {
                $DB->set_field('course_modules', 'completion', 2, ['id' => $cm->id]);
                $DB->set_field('course_modules', 'completiongradeitemnumber', 0, ['id' => $cm->id]);
                $DB->set_field('course_modules', 'completionpassgrade', 1, ['id' => $cm->id]);
                $updatedFields = true;
            }
            if ($updatedFields) {
                rebuild_course_cache((int)$course->id, true);
            }
        }
    }

    $quiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = (int)$cm->id;
    $modulecontext = context_module::instance($cm->id);

    $targetCount = (int)$offlineData['question_count'];
    $selected = polarita_select_questions_balanced($offlineData['categories'], $byCategory, $targetCount);
    $variantA = array_map(static fn(array $item): int => $item['questionid'], $selected);
    $variantB = array_reverse($variantA);

    foreach ([1 => $variantA, 2 => $variantB] as $variant => $questions) {
        $group = offlinequiz_get_group($quiz, $variant);
        $quiz->groupid = $group->id;
        $existingIds = array_map('intval', offlinequiz_get_group_question_ids($quiz, $group->id));
        if (!$existingIds && !$quiz->docscreated) {
            foreach ($questions as $qid) {
                if (!offlinequiz_add_offlinequiz_question($qid, $quiz)) {
                    throw new RuntimeException("Otazku {$qid} nelze priradit do offline varianty {$variant}.");
                }
            }
            offlinequiz_update_sumgrades($quiz, $group->id);
        }
    }

    if (!$quiz->docscreated) {
        foreach ([1, 2] as $variant) {
            $group = offlinequiz_get_group($quiz, $variant);
            $quiz->groupid = $group->id;
            $usage = offlinequiz_get_group_template_usage($quiz, $group, $modulecontext);
            $group->questionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext)->get_filename();
            $group->answerfilename = offlinequiz_create_pdf_answer(
                offlinequiz_get_maxanswers($quiz, [$group]),
                $usage,
                $quiz,
                $group,
                $course->id,
                $modulecontext
            )->get_filename();
            $group->correctionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext, true)->get_filename();
            $DB->update_record('offlinequiz_groups', $group);
        }
        $DB->set_field('offlinequiz', 'id_digits', get_config('offlinequiz', 'ID_digits'), ['id' => $quiz->id]);
        $DB->set_field('offlinequiz', 'docscreated', 1, ['id' => $quiz->id]);
        \mod_offlinequiz\event\docs_created::create([
            'context' => $modulecontext,
            'other' => ['offlinequizid' => $quiz->id, 'reportname' => 'createpdfs', 'doctype' => 'PDF'],
        ])->trigger();
    }

    if ((float)$quiz->grade <= 0.0) {
        $DB->set_field('offlinequiz', 'grade', 100.0, ['id' => $quiz->id]);
        $quiz->grade = 100.0;
    }
    if (function_exists('offlinequiz_grade_item_update')) {
        offlinequiz_grade_item_update($quiz);
    }

    $gradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'offlinequiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ]);
    if (!$gradeItem) {
        grade_update(
            'mod/offlinequiz',
            $course->id,
            'mod',
            'offlinequiz',
            $quiz->id,
            0,
            null,
            [
                'itemname' => $quiz->name,
                'gradetype' => GRADE_TYPE_VALUE,
                'grademax' => 100.0,
                'grademin' => 0.0,
                'gradepass' => $passingPct,
            ]
        );
        $gradeItem = grade_item::fetch([
            'courseid' => $course->id,
            'itemtype' => 'mod',
            'itemmodule' => 'offlinequiz',
            'iteminstance' => $quiz->id,
            'itemnumber' => 0,
        ]);
    }
    if (!$gradeItem) {
        throw new RuntimeException("Chybi grade_item pro prezencni zkousku {$shortname}-OFFLINE.");
    }
    $gMax = (float)$gradeItem->grademax > 0.0 ? (float)$gradeItem->grademax : 100.0;
    $targetGradePass = round($gMax * ($passingPct / 100.0), 2);
    $giChanged = false;
    if ((float)$gradeItem->grademax <= 0.0) {
        $gradeItem->grademax = 100.0;
        $giChanged = true;
    }
    if ((float)$gradeItem->gradepass !== $targetGradePass) {
        $gradeItem->gradepass = $targetGradePass;
        $giChanged = true;
    }
    if ($giChanged) {
        $gradeItem->update();
    }

    $resultQuiz = $DB->get_record('offlinequiz', ['id' => $quiz->id], '*', MUST_EXIST);
    $resultQuiz->cmid = (int)$cm->id;
    $resultQuiz->gradeitemid = (int)$gradeItem->id;
    return $resultQuiz;
}

/**
 * Idempotentne vytvori nebo aktualizuje mezistupen po online testu (>= 80 %) pro kurzy s prezencni zkouskou.
 */
function polarita_ensure_online_prep_confirmation(stdClass $course, array $courseData, stdClass $quiz): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $passingPct = (float)$courseData['quiz']['passing_grade_pct'];
    $passingInt = (int)round($passingPct);
    $esc = static fn(string $text): string => htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $moduleTitle = (string)($courseData['online_prep_confirmation_title']
        ?? 'Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky');
    $certTitle = $esc((string)$courseData['certificate_title']);
    $courseName = $esc((string)$courseData['name']);

    $quizGradeItemId = (int)$DB->get_field('grade_items', 'id', [
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ], MUST_EXIST);

    $condition = [
        'op' => '&',
        'c' => [
            ['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct],
        ],
        'showc' => [true],
    ];

    $html = <<<HTML
<div class="polarita-online-priprava-potvrzeni">
  <h3>Potvrzení o absolvování online přípravy</h3>
  <p>Gratulujeme! Úspěšně jste splnil(a) online přípravný test v programu <strong>{$courseName}</strong> (kód <code>{$shortname}</code>) s výsledkem alespoň <strong>{$passingInt} %</strong>.</p>
  <p><strong>Důležité upozornění:</strong> Toto potvrzení dokládá dokončení online přípravné části a <strong>nenahrazuje konečný doklad o složení zkoušky</strong> odborné způsobilosti v elektrotechnice.</p>
  <h4>Jak vybrat termín prezenční komisionální zkoušky</h4>
  <ol>
    <li>Připravte si číslo své objednávky, doklad o ukončeném elektrotechnickém vzdělání, potvrzení o odborné praxi a platný lékařský posudek o zdravotní způsobilosti.</li>
    <li>Pro rezervaci termínu prezenční komisionální zkoušky (zahrnuté v ceně kurzu) kontaktujte studijní oddělení Akademie Polarita na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte kód kurzu <code>{$shortname}</code> a číslo objednávky).</li>
    <li>Prezenční zkouška probíhá před 3člennou zkušební komisí (písemný test arch A/B + ústní přezkoušení).</li>
    <li>Konečný <strong>„{$certTitle}“</strong> v sekci <em>Osvědčení</em> se odemkne výhradně až po zaznamenání vyhovujícího výsledku prezenční komisionální zkoušky (min. {$passingInt} % a splnění prezenčního modulu) a schválení zkušební komisí.</li>
  </ol>
</div>
HTML;

    $cm = polarita_upsert_module($course, 'page', "{$shortname}-ONLINE-PREP", $moduleTitle, [
        'section' => 3,
        'visible' => 1,
        'display' => RESOURCELIB_DISPLAY_AUTO,
        'printintro' => 0,
        'printlastmodified' => 0,
        'contentformat' => FORMAT_HTML,
        'content' => $html,
        'page' => ['text' => $html, 'format' => FORMAT_HTML, 'itemid' => 0],
        'completion' => 2,
        'completionview' => 1,
        'availabilityconditionsjson' => json_encode($condition, JSON_THROW_ON_ERROR),
    ]);

    if (json_decode($cm->availability ?? 'null', true) != $condition) {
        throw new RuntimeException("Potvrzeni online pripravy {$shortname}-ONLINE-PREP nema nastavenou podminku {$passingPct} % z online testu.");
    }

    return $cm;
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_customcert s ostrou sablonou Polarita s.r.o. a dvoustupnovou podminkou pro E2A/Vedouci.
 */
function polarita_ensure_certificate(stdClass $course, array $courseData, stdClass $quiz, ?stdClass $offlineQuiz = null): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $passingPct = (float)$courseData['quiz']['passing_grade_pct'];
    $certTitle = (string)$courseData['certificate_title'];
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $quizGradeItemId = (int)$DB->get_field('grade_items', 'id', [
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ], MUST_EXIST);

    if ($requiresInPerson) {
        if (!$offlineQuiz || empty($offlineQuiz->cmid)) {
            throw new RuntimeException("Kurz {$shortname} vyzaduje prezencni zkousku, ale chybi modul offlinequiz pro podminku dokladu.");
        }
        $offlineGradeItemId = (int)($offlineQuiz->gradeitemid ?? $DB->get_field('grade_items', 'id', [
            'courseid' => $course->id,
            'itemtype' => 'mod',
            'itemmodule' => 'offlinequiz',
            'iteminstance' => $offlineQuiz->id,
            'itemnumber' => 0,
        ], MUST_EXIST));
        $offlinePassingPct = (float)($courseData['offline_quiz']['passing_grade_pct'] ?? $passingPct);

        // Dvoustupnova AND podminka: online test >= 80 % A ZAROVEN prezencni komisionalni zkouska >= 80 % + splneni modulu.
        $condition = [
            'op' => '&',
            'c' => [
                ['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct],
                ['type' => 'grade', 'id' => $offlineGradeItemId, 'min' => $offlinePassingPct],
                ['type' => 'completion', 'cm' => (int)$offlineQuiz->cmid, 'e' => 1],
            ],
            'showc' => [true, true, true],
        ];
        $certIntroHtml = '<p><strong>Podmínka zpřístupnění konečného dokladu:</strong> Tento doklad se zpřístupní výhradně po splnění obou částí programu — online přípravného testu (&ge; ' . (int)round($passingPct) . ' %) <strong>a zároveň</strong> vyhovující prezenční komisionální zkoušky (&ge; ' . (int)round($offlinePassingPct) . ' % a potvrzení splnění komisí). Automatické vydání bez schválení komise je vypnuto.</p>';
    } else {
        $condition = [
            'op' => '&',
            'c' => [['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct]],
            'showc' => [true],
        ];
        $certIntroHtml = '<p><strong>Podmínka zpřístupnění:</strong> Doklad se zpřístupní po dosažení alespoň ' . (int)round($passingPct) . ' % z online testu.</p>';
    }

    $cm = polarita_upsert_module($course, 'customcert', "{$shortname}-CERT", $certTitle, [
        'section' => 3,
        'visible' => 1,
        'introeditor' => ['text' => $certIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
        'showdescription' => 1,
        'availabilityconditionsjson' => json_encode($condition, JSON_THROW_ON_ERROR),
        'emailothers' => '',
        'emailstudents' => 0,
        'emailteachers' => 0,
        'issueautomatically' => 0,
    ]);

    if (json_decode($cm->availability ?? 'null', true) != $condition) {
        throw new RuntimeException("Osvedceni {$shortname}-CERT nema nastavenou pozadovanou podminku dostupnosti.");
    }

    $cert = $DB->get_record('customcert', ['id' => $cm->instance], '*', MUST_EXIST);
    $pages = (new page_repository())->list_by_template((int)$cert->templateid);
    $page = reset($pages);
    if (!$page) {
        throw new RuntimeException("Sablona customcert {$shortname}-CERT nema stranku.");
    }

    $factory = element_factory::build_with_defaults();
    $elements = new element_repository($factory);

    $layoutRows = [
        ['Vydavatel', 'text', 'Polarita s.r.o. · IČO 14180324', 24, 12],
        ['Název osvědčení', 'text', $certTitle, 42, 20],
        ['Potvrzení', 'text', 'Toto osvědčení potvrzuje, že', 70, 12],
        ['Jméno absolventa', 'studentname', '', 82, 18],
        ['Kurz', 'text', 'úspěšně absolvoval(a) program: ' . (string)$courseData['name'], 102, 13],
        ['Kód programu', 'text', 'Kód programu: ' . $shortname, 124, 11],
        ['Popisek data vydání', 'text', 'Datum vydání:', 142, 11],
        ['Datum vydání', 'date', '', 150, 12],
        ['Popisek ověřovacího kódu', 'text', 'Ověřovací kód osvědčení:', 170, 10],
        ['Ověřovací kód', 'code', '', 177, 10],
        ['Ověření QR kódem', 'qrcode', '', 196, 0],
    ];

    foreach ($layoutRows as [$elName, $elType, $elText, $posY, $fontSize]) {
        $record = (object)[
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
            'posx' => 20,
            'posy' => $posY,
            'refpoint' => 0,
            'alignment' => 'L',
        ];
        $elementInstance = $factory->create($elType, $record);

        if ($elType === 'qrcode') {
            $form = (object)['width' => 32, 'height' => 32];
        } elseif ($elType === 'date') {
            $dateItem = defined('CUSTOMCERT_DATE_ISSUE') ? CUSTOMCERT_DATE_ISSUE : -1;
            $dateFormat = 'strftimedatefullshort';
            if (class_exists('\mod_customcert\element_helper')
                    && method_exists('\mod_customcert\element_helper', 'get_date_formats')) {
                $formats = \mod_customcert\element_helper::get_date_formats();
                if (is_array($formats) && $formats) {
                    $keys = array_keys($formats);
                    $dateFormat = isset($formats['strftimedatefullshort'])
                        ? 'strftimedatefullshort'
                        : (string)$keys[0];
                }
            }
            $form = (object)[
                'dateitem' => $dateItem,
                'dateformat' => $dateFormat,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } elseif ($elType === 'code') {
            $form = (object)[
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } else {
            $form = (object)[
                'text' => $elText,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        }

        $record->data = persistence_helper::to_json_data($elementInstance, $form);
        $existingEl = $DB->get_record('customcert_elements', [
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
        ]);

        if ($existingEl) {
            if ($existingEl->data !== $record->data
                    || (int)$existingEl->posx !== 20
                    || (int)$existingEl->posy !== $posY) {
                $existingEl->data = $record->data;
                $existingEl->posx = 20;
                $existingEl->posy = $posY;
                $DB->update_record('customcert_elements', $existingEl);
            }
            continue;
        }

        $elements->create($elementInstance, element_layout::from_record($record));
    }

    return $cert;
}

$admin = get_complete_user_data('username', 'spravce') ?: get_admin();
if (!$admin || !is_siteadmin($admin)) {
    throw new RuntimeException('Chybi ucet spravce Moodle.');
}
\core\session\manager::set_user($admin);

$categoriesByCode = [];
foreach ($payload['question_categories'] as $cat) {
    $categoriesByCode[(string)$cat['code']] = $cat;
}

polarita_configure_site();

$studentRoleId = (int)$DB->get_field('role', 'id', ['shortname' => 'student'], MUST_EXIST);

$summary = [
    'courses_created_or_updated' => 0,
    'lessons_count' => 0,
    'questions_imported' => 0,
    'quizzes_ready' => 0,
    'offlinequizzes_ready' => 0,
    'online_prep_confirmations_ready' => 0,
    'certs_ready' => 0,
];

foreach ($payload['courses'] as $courseData) {
    $shortname = (string)$courseData['code'];

    $transaction = $DB->start_delegated_transaction();
    $course = polarita_ensure_course($courseData);
    $PAGE = new \moodle_page();
    $GLOBALS['PAGE'] = $PAGE;
    $PAGE->set_course($course);

    polarita_ensure_enrolments($course, (string)$courseData['enrol_key'], $studentRoleId);

    $bankCm = polarita_ensure_qbank($course, "{$shortname}-QBANK", "Banka otázek — {$shortname}");
    $neededCategories = array_values(array_unique(array_merge(
        $courseData['quiz']['categories'] ?? [],
        $courseData['offline_quiz']['categories'] ?? []
    )));

    $qResult = polarita_import_questions($bankCm, $neededCategories, $categoriesByCode);
    $summary['questions_imported'] += $qResult['imported'];

    $lessonCms = polarita_ensure_lessons($course, $shortname, $courseData['modules'] ?? []);
    $summary['lessons_count'] += count($lessonCms);

    polarita_ensure_course_guidance($course, $courseData, $lessonCms);

    $quiz = polarita_ensure_quiz($course, $courseData, $qResult['by_category'], $lessonCms);
    $summary['quizzes_ready']++;

    $transaction->allow_commit();

    $offlineQuiz = null;
    if (!empty($courseData['offline_quiz'])) {
        $offlineTx = $DB->start_delegated_transaction();
        $offlinePassingPct = (float)($courseData['offline_quiz']['passing_grade_pct'] ?? $courseData['passing_grade_pct'] ?? 80.0);
        $offlineQuiz = polarita_ensure_offlinequiz($course, $shortname, $courseData['offline_quiz'], $qResult['by_category'], $offlinePassingPct);
        $offlineTx->allow_commit();
        $summary['offlinequizzes_ready']++;
    }

    $certTx = $DB->start_delegated_transaction();
    if ($offlineQuiz !== null) {
        polarita_ensure_online_prep_confirmation($course, $courseData, $quiz);
        $summary['online_prep_confirmations_ready']++;
    }
    polarita_ensure_certificate($course, $courseData, $quiz, $offlineQuiz);
    $summary['certs_ready']++;
    $certTx->allow_commit();

    rebuild_course_cache((int)$course->id, true);
    $summary['courses_created_or_updated']++;
}

echo json_encode($summary, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR) . "\n";
