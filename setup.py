"""
flagpole
=====
Flagpole is a Flag arg parser to build out a dictionary with optional keys.
:copyright: (c) 2017 by Netflix, see AUTHORS for more
:license: Apache, see LICENSE for more details.
"""
from setuptools import setup
import os

ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__)))

install_requires = []

tests_require = ["pytest"]

docs_require = []

dev_require = ["pre-commit"]

with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
    long_description = f.read()

setup(
    name="flagpole",
    version="1.2.0",
    author="Patrick Kelley",
    author_email="patrickbarrettkelley@gmail.com",
    url="https://github.com/scriptsrc/flagpole",
    description="Flagpole is a Flag arg parser to build out a dictionary with optional keys.",
    long_description=long_description,
    long_description_content_type="text/markdown",
    license="Apache-2.0",
    packages=["flagpole"],
    include_package_data=True,
    zip_safe=False,
    python_requires=">=3.10",
    install_requires=install_requires,
    extras_require={"tests": tests_require, "docs": docs_require, "dev": dev_require},
    classifiers=[
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Programming Language :: Python :: 3.14",
        "Programming Language :: Python :: 3.15",
        "Operating System :: OS Independent",
    ],
    project_urls={
        "Source": "https://github.com/scriptsrc/flagpole",
        "Issues": "https://github.com/scriptsrc/flagpole/issues",
    },
)
