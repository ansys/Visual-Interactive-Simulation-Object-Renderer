.. _prerequisites-index:

Prerequisites
#############

.. role:: ansys-gold

Check that you have the knowledge, software, and design prerequisites that
you need for running VISOR.

Python interpreter
******************

.. note::
   :class: note

   These Python versions are supported: :bdg-success:`3.11` :bdg-success:`3.12` :bdg-success:`3.13` :bdg-success:`3.14`


To use VISOR, you must have a supported Python package installed on
your system. You can download the latest version of Python from the official
`Python website <https://www.python.org/downloads/>`_, or follow the
`Python installation instructions <https://dev-docs.solutions.ansys.com/version/stable/getting_started/prerequisites/python_interpreter.html>`_
in the Ansys Solution Application Framework documentation.


Operating system
****************

VISOR is supported only on Windows and Linux.

On Windows, VISOR is supported natively or in a Docker container. Running VISOR directly in Windows
Subsystem for Linux (WSL) is not supported.


Graphics hardware
*****************

In SERVER and PARAVIEW rendering modes, VISOR renders on the server's GPU, not on the machine that runs the browser.
On large models, rendering and picking will be faster on a machine with a discrete GPU than on a machine with an
integrated GPU.

On laptops and workstations with both an integrated GPU and a discrete GPU (for example, Intel graphics with an NVIDIA
GPU) we recommend setting the discrete GPU as the preferred GPU for Python (and, for PARAVIEW mode, ``pvserver``).
See your operating system or GPU vendor's documentation for how to do this.

