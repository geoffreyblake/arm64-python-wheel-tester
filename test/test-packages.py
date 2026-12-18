#!/usr/bin/env python3

import re
import os
import gzip
import json
import stat
import time
import yaml
import argparse
import tempfile
import importlib
import itertools
import subprocess
import multiprocessing
from datetime import datetime
from collections import defaultdict

process_results = importlib.import_module("generate-report")
generate_website = importlib.import_module("fetch-and-publish")

SLOW_INSTALL_TIME = 60
# container-script.sh prints this line, then the end of the dry run's output, when the dry run fails
DRYRUN_FAILED = 'The dry run, with the latest releases, failed:\n'
TIMEOUT = 600
# Far more than any test's own memory (0.6 GiB at most); the torch tests'
# page cache, which reaches 12 GiB without a limit, is reclaimed at the limit.
MEMORY_LIMIT = '8g'
# About 50 times the largest pip report seen (apache-beam's, 0.3 MiB)
MAX_REPORT_SIZE = 16 * 1024 * 1024


def main():
    parser = argparse.ArgumentParser(description="Run wheel tests")
    parser.add_argument('--ignore', type=str, action='append', help='Ignore tests with the specified name; can be used more than once.', default=[])
    parser.add_argument('--container', type=str, nargs='*', help='Specify which containers to test')
    parser.add_argument('--packages', type=str, nargs='*', help='Specify which packages to test')
    parser.add_argument('--skip-webpage', action='store_true', help='Do not generate the web report')
    parser.add_argument('--results-dir', type=str, help='Local directory containing previous result files', default=None)
    parser.add_argument('--results-branch', type=str, help='Git branch containing previous result files (e.g. fork/gh-pages)', default=None)
    parser.add_argument('--repo-path', type=str, help='Path to the git repo (for use with --results-branch)', default='.')
    args = parser.parse_args()

    # change working directory the path of this script
    os.chdir(os.path.dirname(os.path.realpath(__file__)))
    with open('packages.yaml') as f:
        packages = yaml.safe_load(f.read())

    def get_test_set():
        package_managers = {
            'CONDA': 'container-conda-test.sh',
            'PIP': 'container-script.sh',
            'APT': 'container-apt-test.sh',
            'YUM': 'container-yum-test.sh',
        }
        containers = {
            'jammy': ['PIP'],
            'noble': ['PIP'],
            'resolute': ['PIP'],
            'amazon-linux2023': ['PIP'],
            'amazon-linux2023-py311': ['PIP'],
            'amazon-linux2023-py313': ['PIP'],
        }
        if args.container is not None and len(args.container) > 0:
            test_containers = args.container
        else:
            test_containers = containers.keys()
        # this is three nested loops in one
        for package, package_manager, container in itertools.product(packages['packages'], package_managers.keys(), test_containers):
            package_list_key = f'{package_manager}_NAME'
            if package_list_key not in package or package_manager not in containers[container]:
                continue
            if args.packages is not None and package['PKG_NAME'] not in args.packages:
                continue
            package_main_name = re.findall(r'([\S]+)', package['PKG_NAME'])[0]
            package_list = package[package_list_key]
            package['main_name'] = package_main_name
            py_script = package['PKG_TEST']
            # to preserve compatibility in the result json files, don't label the pip tests in the test name
            if package_manager == 'PIP':
                test_name = container
            else:
                test_name = f'{container}-{package_manager.lower()}'
            test_shell_script = package_managers[package_manager]
            yield (package_main_name, package_list, container, test_shell_script, py_script, test_name, package_manager)

    results_list = []
    with multiprocessing.Pool(processes=os.cpu_count()) as pool:
        for result in pool.imap_unordered(do_test_lambda, get_test_set()):
            results_list.append(result)

    # remove the tests' work directories
    subprocess.run('rm -rf work_*', shell=True)

    results = defaultdict(dict)
    for result in results_list:
        results[result['wheel']][result['test-name']] = result
        del result['wheel']
        del result['test-name']

    output_dir = 'results'
    try:
        os.mkdir(output_dir)
    except FileExistsError:
        pass
    now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    new_results_file = f'{output_dir}/results-{now}.json.gz'
    with gzip.open(new_results_file, 'wt') as f:
        json.dump(results, f, indent=2)

    print("process results...")
    # Also generate an html report of the results
    html = process_results.print_table_by_distro_report([new_results_file], ignore_tests=args.ignore)
    with open(f'{output_dir}/report-{now}.html', 'w') as f:
        f.write(html)

    if args.skip_webpage:
        return

    # Run the GitHub pages generator
    print("generate the website...")
    generate_website.generate_website(output_dir='build',
            new_results=new_results_file,
            compare_weekday_num=0,
            ignore_tests=args.ignore,
            results_dir=args.results_dir,
            results_branch=args.results_branch,
            repo_path=args.repo_path)


def do_test_lambda(x):
    return do_test(*x)


def process_pip_report(report, package):
    result = None
    try:
        install_data = json.loads(read_pip_report(report))
        # assume the primary package is the first one listed
        for entry in install_data["install"]:
            metadata = entry["metadata"]
            if metadata["name"].lower() == package.lower():
                # The results file goes to gh-pages, so take no huge version string
                if isinstance(metadata["version"], str) and len(metadata["version"]) <= 64:
                    result = metadata["version"]
                break
    except FileNotFoundError:
        print(f"No report file {report}")
    except Exception as e:
        print(f"Cannot use pip report {report}: {e!r}")

    return result


def read_pip_report(path):
    """Read a pip report from a test's work directory, where the package can put
    anything: only a regular file, so that a FIFO cannot block the worker or a
    symlink to /dev/zero fill the host's memory, and at most MAX_REPORT_SIZE bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('not a regular file')
        data = os.read(fd, MAX_REPORT_SIZE + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_REPORT_SIZE:
        raise ValueError(f'larger than {MAX_REPORT_SIZE} bytes')
    return data


def do_test(package_main_name, package_list, container, test_sh_script, test_py_script, test_name, package_manager):
    result = {
        'test-passed': False,
        'build-required': False,
        'binary-wheel': False,
        'slow-install': False,
        'latest-version': None,
        'installed-version': None,
        'dryrun-failed': False,
        'timeout': False,
        'runtime': 0,
        'wheel': package_main_name,
        'test-name': test_name,
    }
    # A fresh directory for each test, and the script read-only, so that a
    # package cannot change another test's script or pip reports.
    work_dir = os.path.relpath(tempfile.mkdtemp(prefix='work_', dir='.'))
    with open(f'{work_dir}/test-script.py', 'w') as f:
        f.write(test_py_script)
    wd = os.environ['WORK_PATH']
    start = time.time()
    limits = [
            # The package runs as the images' unprivileged user, with no
            # capabilities, and setuid binaries cannot give it any.
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            # Without limits, one test's build or payload can take the cores,
            # memory or process table from the tests beside it.
            '--pids-limit', '1024', '--cpus', '2',
            '--memory', MEMORY_LIMIT, '--memory-swap', MEMORY_LIMIT]
    # The venv is a new volume, which Docker fills from the image, so that the
    # test's second container can use what this one installs.
    container_id, return_code, oom_killed, timed_out, log = run_container(limits + [
            '-v', f'{wd}/{work_dir}:/io', '-v', '/python-venv',
            '-v', f'{wd}/{test_sh_script}:/opt/wheel-tester/{test_sh_script}:ro',
            '--env', f'PACKAGE_LIST={package_list}',
            f'wheel-tester/{container}',
            'bash', f'/opt/wheel-tester/{test_sh_script}'], start + TIMEOUT)
    container_ids = [container_id]
    output, dryrun_failed, dryrun_output = log.partition(DRYRUN_FAILED)
    result['dryrun-failed'] = bool(dryrun_failed)

    if time.time() - start > SLOW_INSTALL_TIME:
        result['slow-install'] = True

    if re.search(r'Building wheel for', output) is not None:
        result['build-required'] = True

    if re.search(f'Downloading {package_main_name}[^\n]*aarch64[^\n]*whl', output) is not None:
        result['binary-wheel'] = True

    # Primary package assumed the first listed
    primary_package = package_list.split()[0] 
    if latest_version := process_pip_report(f"{work_dir}/pip_latest.json", primary_package):
        result["latest-version"] = latest_version
    if binary_version := process_pip_report(f"{work_dir}/pip_binary.json", primary_package):
        result['installed-version'] = binary_version

    # Installing a wheel runs none of its code; importing it does, so the test
    # runs in a second container with no network.
    if container_id and return_code == 0 and not timed_out:
        container_id, return_code, test_oom_killed, timed_out, log = run_container(limits + [
                '--volumes-from', container_id, '--network', 'none', '-w', '/io',
                f'wheel-tester/{container}',
                'python3', 'test-script.py'], start + TIMEOUT)
        container_ids.append(container_id)
        oom_killed = oom_killed or test_oom_killed
        output += log
        if return_code not in (0, None):
            output += '\nThe test ran with no network.\n'

    if return_code is None:
        print(f"{package_manager}: Package {package_main_name} on {test_name} failed to start container: {log}")
    result['runtime'] = time.time() - start
    result['timeout'] = timed_out
    if timed_out:
        print(f"{package_manager}: Package {package_main_name} on {test_name} TIMED OUT!!")
    if oom_killed:
        output += f'\nThe test used more than {MEMORY_LIMIT} of memory, and a process in it was killed.\n'

    if not result['timeout'] and return_code == 0:
        result['test-passed'] = True

    # Each night's file stays on gh-pages, so keep only the end of a failed test's log
    # (the report shows its last 20 lines), or, for a passing test, the end of its failed dry run
    if not result['test-passed']:
        result['output'] = '\n'.join(output.splitlines()[-50:])
    elif result['dryrun-failed']:
        result['output'] = '\n'.join((dryrun_failed + dryrun_output).splitlines()[:20])
    else:
        result['output'] = ''

    outcome = "passed" if result['test-passed'] else "failed"
    print(f"{package_manager}: Package {package_main_name} on {test_name} {outcome}.")

    # With -v, whichever of the two goes last takes the venv volume with it.
    subprocess.run(['docker', 'container', 'rm', '-v'] + [c for c in container_ids if c],
            encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    return result


def run_container(args, deadline):
    """Run `docker run -d ARGS` and wait for the container to exit, stopping it
    at the deadline. Returns its ID (None if it was not created), its exit code
    (None if it did not start), whether a process in it was killed for memory,
    whether it was stopped, and its log (docker run's error if it did not start)."""
    proc = subprocess.run(['docker', 'run', '-d'] + args,
            encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    container_id = proc.stdout.strip()
    if proc.returncode != 0 or not container_id:
        # A container that was created but did not start still needs removing.
        return container_id or None, None, False, False, proc.stderr

    timed_out = False
    while True:
        time.sleep(1)
        proc = subprocess.run(['docker', 'container', 'inspect', '-f', '{{ .State.Running }}', container_id],
                encoding='utf-8', stdout=subprocess.PIPE)
        if proc.stdout.strip() != "true":
            break
        elif time.time() > deadline:
            timed_out = True
            subprocess.run(['docker', 'stop', container_id])
            break

    proc = subprocess.run(['docker', 'container', 'inspect', '-f', '{{ .State.ExitCode }} {{ .State.OOMKilled }}', container_id],
            encoding='utf-8', stdout=subprocess.PIPE)
    exit_code, oom_killed = proc.stdout.split()
    proc = subprocess.run(['docker', 'logs', container_id],
            encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return container_id, int(exit_code), oom_killed == 'true', timed_out, proc.stdout


if __name__ == '__main__':
    main()
