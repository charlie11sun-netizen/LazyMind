"""Run PPTAgent v2.0.0 free-form generation with signed-in Codex."""

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from .cases import DATASET_CASES, case_files
from .generation import EFFORT, model_session


RELEASE = 'v2.0.0'
REVISION = '4662869b06322f51c41e9bf07aca6497dd76f17e'
PATCH = Path(__file__).with_name('pptagent-v2-compat.patch')


def validate_checkout(checkout):
    revision = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'],
                                       text=True).strip()
    if revision != REVISION:
        raise ValueError(f'Expected PPTAgent {RELEASE} ({REVISION}), got {revision}')
    package = checkout / 'deeppresenter' / 'deeppresenter'
    if not (package / 'main.py').is_file():
        raise FileNotFoundError(f'PPTAgent free-form code is missing: {package}')
    return package


def write_config(package, config_dir, target, sandbox_image):
    model, base_url, nonce = target
    model_config = dict(model=model, base_url=base_url, api_key=nonce, is_multimodal=True,
                        sampling_parameters={'reasoning_effort': EFFORT},
                        client_kwargs={'max_retries': 0, 'timeout': 250})
    specs = {spec['name']: spec for spec in json.loads((package / 'mcp.json').read_text())}
    tools = specs['deeppresenter']
    tools['command'] = sys.executable
    tools['args'] = [str(package / 'tools' / 'server.py'), '$WORKSPACE']
    tools['env'] = {
        'DEEPPRESENTER_CONFIG_FILE': str(config_dir / 'config.yaml'),
        'PYTHONPATH': os.environ['PYTHONPATH'],
        'PATH': os.environ['PATH'],
        'MINERU_API_KEY': '',
        'FIRECRAWL_API_KEY': '',
        'TAVILY_API_KEY': '',
    }
    if 'PLAYWRIGHT_BROWSERS_PATH' in os.environ:
        tools['env']['PLAYWRIGHT_BROWSERS_PATH'] = os.environ['PLAYWRIGHT_BROWSERS_PATH']
    tools['exclude_tools'] = [
        'image_generation', 'download_file', 'fetch_url',
        'search_papers', 'get_paper_authors', 'get_scholar_details',
    ]
    sandbox = specs['desktop_commander']
    sandbox['args'][1:3] = ['--network', 'none']
    sandbox['args'][-1] = sandbox_image
    mcp_path = config_dir / 'mcp.json'
    mcp_path.write_text(json.dumps([tools, sandbox]), encoding='utf-8')
    # The upstream config requires t2i_model even when its image tool is excluded.
    settings = dict.fromkeys(('research_agent', 'design_agent', 'long_context_model',
                              'vision_model', 't2i_model'), model_config)
    # JSON is supported by the upstream YAML loader.
    (config_dir / 'config.yaml').write_text(
        json.dumps({'mcp_config_file': str(mcp_path), **settings}), encoding='utf-8')


async def generate(work, prompt, attachment):
    from deeppresenter.main import AgentLoop
    from deeppresenter.utils.typings import ConvertType, InputRequest
    from deeppresenter.utils.webview import PlaywrightConverter
    from pypdf import PdfReader

    request = InputRequest(instruction=prompt.read_text(encoding='utf-8'),
                           attachments=[str(attachment)], convert_type=ConvertType.DEEPPRESENTER)
    agent = AgentLoop(workspace=work, language='en')
    try:
        async for event in agent.run(request):
            for call in getattr(event, 'tool_calls', None) or ():
                print('PPTAgent tool', call.function.name, flush=True)
    finally:
        if PlaywrightConverter._browser is not None:
            await PlaywrightConverter._browser.close()
            await PlaywrightConverter._playwright.stop()
    pdf = Path(agent.intermediate_output['pdf']).resolve()
    html = Path(agent.intermediate_output['slide_html_dir']).resolve()
    for artifact in (pdf, html):
        if not artifact.is_relative_to(work):
            raise ValueError(f'PPTAgent output must be inside its run directory: {artifact}')
    pages = len(PdfReader(pdf).pages)
    if not pages or pages != len(list(html.glob('*.html'))):
        raise ValueError('PPTAgent PDF does not match the generated HTML slide count')
    return pdf, html, pages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--checkout', type=Path, required=True)
    parser.add_argument('--dataset', choices=DATASET_CASES, required=True)
    parser.add_argument('--sandbox-image', default='deeppresenter-sandbox:latest')
    parser.add_argument('--check-inputs', action='store_true',
                        help='Verify the dataset files and upstream revision without generating slides')
    args = parser.parse_args()
    os.umask(0o077)
    checkout = args.checkout.resolve()
    package = validate_checkout(checkout)
    case = DATASET_CASES[args.dataset]
    prompt, attachment = case_files(case, args.cases)
    result = {'method': 'PPTAgent', 'release': RELEASE, 'upstream_revision': REVISION,
              'variant': 'free-form', 'dataset': args.dataset, 'task': case,
              'prompt_sha256': sha256(prompt.read_bytes()).hexdigest(),
              'material_sha256': sha256(attachment.read_bytes()).hexdigest()}
    if args.check_inputs:
        print(json.dumps(result, indent=2))
        return

    subprocess.run(['git', '-C', str(checkout), 'apply', '--reverse', '--check', str(PATCH)], check=True)
    subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', args.sandbox_image],
                   check=True, stdout=subprocess.DEVNULL, timeout=30)
    output = args.output.resolve()
    work = output / f'pptagent-{uuid4().hex[:12]}'
    os.environ['DEEPPRESENTER_WORKSPACE_BASE'] = str(output)
    os.environ['CONTEXT_LENGTH_LIMIT'] = '120000'
    source_path = str(package.parent)
    sys.path.insert(0, source_path)
    if os.environ.get('PYTHONPATH'):
        source_path += os.pathsep + os.environ['PYTHONPATH']
    os.environ['PYTHONPATH'] = source_path
    start = time.monotonic()
    with model_session('codex', output) as target, TemporaryDirectory(prefix='pptagent-v2-') as private:
        output.mkdir(parents=True)
        (work / 'slides').mkdir(parents=True)
        config_dir = Path(private)
        write_config(package, config_dir, target, args.sandbox_image)
        os.environ['DEEPPRESENTER_CONFIG_FILE'] = str(config_dir / 'config.yaml')
        pdf, html, pages = asyncio.run(generate(work, prompt, attachment))
    final_pdf = output / 'slides.pdf'
    shutil.copyfile(pdf, final_pdf)
    result.update(backend='codex', auth='chatgpt', model=target[0], effort=EFFORT,
                  sandbox_image=args.sandbox_image, pages=pages,
                  output=str(final_pdf), html_dir=str(html),
                  pdf_sha256=sha256(final_pdf.read_bytes()).hexdigest(),
                  elapsed_seconds=round(time.monotonic() - start, 1))
    (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(final_pdf, flush=True)


if __name__ == '__main__':
    main()
