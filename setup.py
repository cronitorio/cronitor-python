from setuptools import setup, find_packages

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

setup(
    name='monitorio-sdk',
    version='4.13.0',
    packages=find_packages(),
    url='https://github.com/monitor-io/monitorio-python',
    license='MIT License',
    author='August Flanagan',
    author_email='august@monitor.io',
    description='A lightweight Python client for Monitor.io.',
    long_description = long_description,
    long_description_content_type = 'text/markdown',
    install_requires=[
        'requests',
        'pyyaml',
        'humanize',
        'urllib3'
    ],
    python_requires='>=3.8',
    classifiers=[
        'Programming Language :: Python :: 3',
        'Programming Language :: Python :: 3.8',
        'Programming Language :: Python :: 3.9',
        'Programming Language :: Python :: 3.10',
        'Programming Language :: Python :: 3.11',
        'Programming Language :: Python :: 3.12',
        'Programming Language :: Python :: 3.13',
        'Programming Language :: Python :: 3.14',
        'Programming Language :: Python :: 3.15',
    ],
    entry_points=dict(console_scripts=['monitorio = monitorio.__main__:main'])
)
