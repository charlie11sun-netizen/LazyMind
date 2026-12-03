"""Score one deck with its dataset rubric and optional paper rubrics."""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from ..cases import DATASET_CASES, case_files
from . import papers, presentbench, slidesgen
from .codex import Codex, EFFORT, MODEL
from .runner import Progress, digest, lock, read, render_pdf, save, slide_count, totals


def json_digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def prepare(args):
    import pymupdf

    output = args.out
    prompt, material = case_files(DATASET_CASES[args.dataset], args.cases)
    pptx = args.pptx.resolve() if args.pptx else None
    count = slide_count(pptx) if pptx else None
    source = {
        'dataset': args.dataset, 'task': DATASET_CASES[args.dataset],
        'pptx_sha256': digest(pptx) if pptx else None,
        'case_prompt_sha256': digest(prompt), 'case_material_sha256': digest(material),
    }
    manifest = output / 'artifact.json'
    previous = read(manifest) if manifest.is_file() else None
    if previous and any(previous[key] != value for key, value in source.items()):
        raise ValueError('Output directory belongs to a different deck or dataset')
    if args.pdf:
        pdf = args.pdf.resolve()
    else:
        rendered = output / 'rendered'
        rendered.mkdir(exist_ok=True)
        pdf = rendered / f'{pptx.stem}.pdf'
        if not pdf.is_file() or previous is None:
            pdf = render_pdf(pptx, rendered)
    with pymupdf.open(pdf) as document:
        if not document.is_pdf or not len(document):
            raise ValueError('The input must be a nonempty PDF')
        if count is not None and len(document) != count:
            raise ValueError(f'The PDF must contain {count} pages to match the PPTX')
        source['pages'] = len(document)
    source['pdf_sha256'] = digest(pdf)
    if previous and previous != source:
        raise ValueError('Output directory belongs to a different PDF render')
    save(manifest, source)

    templates = prepared_papers = None
    local = {}
    if not args.dataset_only:
        templates = papers.load_prompts(args.deeppresenter)
        prepared_papers = papers.prepare(pdf, output, args.dataset, args.presenter_python)
        local.update(deeppresenter_constraints=prepared_papers[2], deepslides_balance=prepared_papers[3])
    if args.dataset == 'presentbench':
        prepared_dataset, rubric = presentbench.prepare(args.dataset_code, args.presentbench_data, pdf,
                                                        material, output)
        local['presentbench_deterministic_checks'] = prepared_dataset[2]
    else:
        prepared_dataset, rubric = slidesgen.prepare(args.dataset_code, pdf, output)
        local['slidesgen_editability'] = slidesgen.editability_evidence(pptx) if pptx else None
        if args.aesthetics_model:
            local['slidesgen_aesthetics'] = slidesgen.aesthetics(args.dataset_code, prepared_dataset[0],
                                                                output, args.aesthetics_model)
    save(output / 'preparation.json', local)
    rubrics = [rubric] if args.dataset_only else [templates, papers.DEEPSLIDES, rubric]
    fingerprints = {**source, 'rubrics_sha256': json_digest(rubrics),
                    'deterministic_sha256': json_digest({k: v for k, v in local.items()
                                                         if k != 'slidesgen_aesthetics'})}
    return source, fingerprints, local, prepared_papers, prepared_dataset, templates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', choices=DATASET_CASES, required=True)
    parser.add_argument('--pptx', type=Path, help='PowerPoint deck. Required for editability evidence.')
    parser.add_argument('--pdf', type=Path, help='Native PDF deck or matching PDF render of --pptx.')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cases', type=Path, required=True)
    parser.add_argument('--deeppresenter', type=Path, help='DeepPresenter checkout for the paper rubrics')
    parser.add_argument('--presenter-python', type=Path, default=Path(sys.executable),
                        help='Python with the pinned DeepPresenter checkout installed')
    parser.add_argument('--dataset-code', type=Path, required=True)
    parser.add_argument('--presentbench-data', type=Path)
    parser.add_argument('--aesthetics-model', type=Path, help='Local SlidesGen-Bench layout detector weights')
    parser.add_argument('--dataset-only', action='store_true',
                        help='Apply only the selected dataset rubric')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--model-concurrency', type=int, choices=(1, 2), default=1,
                        help='Maximum concurrent independent Codex scoring requests')
    args = parser.parse_args()
    if not args.pptx and not args.pdf:
        parser.error('provide --pptx, --pdf, or both for the same deck')
    if not args.dataset_only and not args.deeppresenter:
        parser.error('--deeppresenter is required when scoring with the paper rubrics')
    if args.dataset == 'presentbench' and not args.presentbench_data:
        parser.error('--presentbench-data is required with PresentBench')
    if args.dataset == 'presentbench' and args.aesthetics_model:
        parser.error('--aesthetics-model applies to SlidesGen-Bench')
    os.umask(0o077)
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    with lock(args.out):
        source, fingerprints, local, prepared_papers, prepared_dataset, templates = prepare(args)
        if args.prepare_only:
            print(args.out / 'preparation.json')
            return
        progress = Progress(args.out, fingerprints)
        results = args.out / 'scores.json'
        if results.is_file() and progress.path.is_file():
            if args.dataset == 'slidesgen' and args.aesthetics_model:
                previous = read(results)
                previous['dataset_scores']['aesthetics'] = local['slidesgen_aesthetics']
                save(results, previous)
            print(results)
            return
        paper_scores = None
        with ExitStack() as stack:
            codex = stack.enter_context(Codex(args.out / 'codex'))
            if args.model_concurrency == 2:
                progress.second_codex = stack.enter_context(Codex(args.out / 'codex-worker-2'))
            if not args.dataset_only:
                paper_scores = papers.run(codex, progress, prepared_papers, templates)
            if args.dataset == 'presentbench':
                dataset_scores = presentbench.run(codex, progress, prepared_dataset, args.out)
            else:
                dataset_scores = {**slidesgen.run(codex, progress, prepared_dataset),
                                  'editability': local['slidesgen_editability'],
                                  'aesthetics': local.get('slidesgen_aesthetics')}
        report = {
            'artifact': source, 'judge': {'model': MODEL, 'effort': EFFORT, 'auth': 'chatgpt'},
            'dataset_scores': dataset_scores,
            'usage': {'scoring': progress.data['usage'],
                      'warmup': totals([item['usage'] for item in progress.data['warmups']])},
        }
        if paper_scores is not None:
            report['paper_scores'] = paper_scores
        save(results, report)
        print(results)


if __name__ == '__main__':
    main()
