import itertools
import json
import kubernetes as k8s
import os
import time
import secrets

from reframe.core.backends import register_scheduler
from reframe.core.exceptions import JobError, JobSchedulerError
from reframe.core.schedulers import JobScheduler, Job
from reframe.utility import osext

class _KubernetesJob(Job):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._job_name = None
        self._pod_name = None
        self._namespace = None
        self._manifest_path = None
        self._cancelled = False

    @property
    def job_name(self):
        return self._job_name

    @property
    def pod_name(self):
        return self._pod_name

    @property
    def namespace(self):
        return self._namespace

    @property
    def manifest_path(self):
        return self._manifest_path

    @property
    def cancelled(self):
        return self._cancelled

@register_scheduler('k8s')
class KubernetesJobScheduler(JobScheduler):
    '''Kubernetes job scheduler for ReFrame.

    Submits tests as Kubernetes batch jobs using kubernetes API. Intended for use
    with tests that inherit from TestInContainer.

    Any scheduler that submits container jobs should set:
        container_scheduler = True

    This convention allows TestInContainer (and its subclasses) to detect
    container-aware schedulers without hardcoding scheduler names.

    Usage in site_configuration partitions:
        {
            'name': '<partition name>',
            'scheduler': 'k8s',
            'launcher': 'local',
            'access': [
                '--image=<image>:latest',
                '--namespace=benchmarks',
            ],
        }
    '''

    container_scheduler = True

    _MAX_NAME_LEN = 63
    _SUFFIX_LEN = 6  # hex chars
    _BASE_NAME_LEN = _MAX_NAME_LEN - _SUFFIX_LEN - 1

    def __init__(self):
        super().__init__()
        k8s.config.load_kube_config()
        self.core_api: k8s.client.CoreV1Api = k8s.client.CoreV1Api()
        self.batch_api: k8s.client.BatchV1Api = k8s.client.BatchV1Api()

    @staticmethod
    def _namespace_from_options(job):
        for opt in (*job.sched_access, *job.options, *job.cli_options):
            if opt.startswith('--namespace='):
                return opt.split('=', 1)[1]
        return 'default'

    @staticmethod
    def _pull_policy_from_options(job):
        for opt in (*job.sched_access, *job.options, *job.cli_options):
            if opt.startswith('--pull-policy='):
                return opt.split('=', 1)[1]
        return None

    def _build_manifest(self, job: _KubernetesJob):
        job_name = job._job_name
        namespace = job._namespace

        command = f"{job.container_precmd}\necho Workflow start: $(date \"+%Y-%m-%d %H:%M:%S\")\n{job.container_cmd}\necho Workflow end: $(date \"+%Y-%m-%d %H:%M:%S\")"
        container = {
            'name': job_name,
            'image': job.container_image.replace("docker://", ""),
            'command':  ["/bin/bash", "-c", command],
        }
        if job.env_variables:
            container['env'] = [{"name": k, "value": v} for k, v in job.env_variables.items()]

        pull_policy = self._pull_policy_from_options(job)
        if pull_policy:
            container['imagePullPolicy'] = pull_policy

        if job.num_cpus_per_task:
            container['resources'] = {
                'requests': {'cpu': str(job.num_cpus_per_task)},
                'limits': {'cpu': str(job.num_cpus_per_task)},
            }

        job_spec = {
            'backoffLimit': 0,
            'template': {
                'spec': {
                    'restartPolicy': 'Never',
                    'containers': [container],
                }
            },
        }

        if job.time_limit is not None:
            job_spec['activeDeadlineSeconds'] = int(job.time_limit)

        return {
            'apiVersion': 'batch/v1',
            'kind': 'Job',
            'metadata': {'name': job_name, 'namespace': namespace},
            'spec': job_spec,
        }

    def make_job(self, *args, **kwargs):
        return _KubernetesJob(*args, **kwargs)

    def emit_preamble(self, job):
        return []

    def allnodes(self):
        raise NotImplementedError('k8s scheduler does not support node listing')

    def filternodes(self, job, nodes):
        raise NotImplementedError('k8s scheduler does not support node filtering')

    def submit(self, job: _KubernetesJob):
        open(os.path.join(job.outputdir.replace('/output/', '/stage/'), job.stdout), 'w').close()
        open(os.path.join(job.outputdir.replace('/output/', '/stage/'), job.stderr), 'w').close()
        
        job._namespace = self._namespace_from_options(job)
        base_name = job.name.lower()[:self._BASE_NAME_LEN].replace("_", "-")
        job._job_name = self._unique_pod_name(base_name, job._namespace)

        manifest = self._build_manifest(job)

        self.batch_api.create_namespaced_job(namespace=job._namespace, body=manifest)


        pod_list = self.core_api.list_namespaced_pod(job._namespace, label_selector=f"job-name={job._job_name}").items
        pod_names = [p.metadata.name for p in pod_list]
        # if(len(pod_names) > 0):
        #     job._pod_name = pod_names[0]
        # else:
        #     raise JobSchedulerError(f"No pod has been successfully launched by job {job._job_name}")
        job._pod_name = pod_names[0] if len(pod_names > 0) else ""
        job._jobid = job._job_name
        job._submit_time = time.time()
        job._state = 'QUEUED'
        self.log(f'submitted k8s job: {job._jobid}')

    def cancel(self, job):
        try:
            self.batch_api.delete_namespaced_job(job._job_name, job._namespace)
        except k8s.client.ApiException as e:
            if e.status != 404:
                raise
        job._cancelled = True
        job._state = 'COMPLETED'

    def wait(self, job):
        intervals = itertools.cycle([1, 2, 3])
        while not self.finished(job):
            self.poll(job)
            time.sleep(next(intervals))

    def finished(self, job):
        if job._state != 'COMPLETED':
            return False
        return True

    def poll(self, *jobs):
        for job in jobs:
            if job is not None and job._jobid is not None:
                self._poll_job(job)

    def _poll_job(self, job):
        if job._state == 'COMPLETED':
            return

        try:
            job_info = self.batch_api.read_namespaced_job(job._job_name, job._namespace)
        except k8s.client.ApiException as e:
            if e.status == 404:
                job._state = 'COMPLETED'
                job._exitcode = 1
                self._retrieve_logs(job)
            else:
                self.log(f'Job read error for {job._job_name}: {e.status}; {e.reason}')
            return
        
        for cond in job_info.status.conditions or []:
            ctype = cond.type
            if cond.status != 'True':
                continue
            if ctype == 'Complete':
                job._state = 'COMPLETED'
                job._exitcode = 0
                self._retrieve_logs(job)
                return
            if ctype == 'Failed':
                job._state = 'COMPLETED'
                job._exitcode = 1
                self._retrieve_logs(job)
                return

        job._state = 'RUNNING' if (job_info.status.active or 0) > 0 else 'QUEUED'
        if(job._state == 'QUEUED' and job.max_pending_time and time.time() - job._submit_time >= job.max_pending_time):
            self.cancel(job)
            job._exception = JobError('Maximum pending time exceeded', job.jobid)


    def _job_status(self, name, namespace):
        '''Return the current status of a k8s job by name.

        Returns one of 'complete', 'failed', 'active' (covers Running/
        Pending), or None if the job does not exist.
        '''
        try:
            job_info: k8s.client.V1Job = self.batch_api.read_namespaced_job(name, namespace=namespace)
        except k8s.client.ApiException as e:
            if e.status == 404:
                return None
            else:
                raise

        status = job_info.status
        for c in status.conditions:
            if c.status != "True":
                continue
            if c.type in ["Complete", "SuccessCriteriaMet"]:
                return 'complete'
            if c.type == "Failed":
                return 'failed'
            
        return 'active'


    def _unique_pod_name(self, base_name, namespace):
        '''Resolve a usable, collision-free pod name for a new job.

        If a job with the candidate name exists but is in a terminal
        state (Complete/Failed), it is deleted and the name is reused.
        If it exists and is still active (Running/Pending), a new name
        with a random suffix is generated instead.
        '''
        candidate = base_name
        while True:
            status = self._job_status(candidate, namespace)

            if status is None:
                return candidate

            if status in ('complete', 'failed'):
                try:
                    self.batch_api.delete_namespaced_job(candidate, namespace=namespace)
                except k8s.client.ApiException as e:
                    if e.status != 404:
                        raise
                return candidate

            # status == 'active': name is taken by a running/pending job
            suffix = secrets.token_hex(self._SUFFIX_LEN // 2)
            candidate = f'{base_name[:self._BASE_NAME_LEN]}-{suffix}'


    def _retrieve_logs(self, job):
        try:
            log = self.core_api.read_namespaced_pod_log(job._pod_name, namespace=job._namespace)
        except k8s.client.ApiException as e:
            if e.status == 404:
                ## Should these be workdir or outputdir?
                open(os.path.join(job.workdir, job.stdout), 'a').close()
                open(os.path.join(job.workdir, job.stderr), 'a').close()
                return
            else:
                raise

        with open(os.path.join(job.outputdir, "container_job.out"), 'w') as f:
            f.write(log)

